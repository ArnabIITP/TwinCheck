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


from .variants import SequenceVariant, _canonical, _sha256_text
from .shrinker import _walk_value_differences

def _variant_mutation_features(base: Mapping[str, Any], variant: SequenceVariant) -> tuple[set[str], set[str]]:
    """Map a candidate to the workflow steps and bounded mutation features it touches."""
    base_steps = list(base.get("steps", []))
    candidate_steps = list(variant.sequence.get("steps", []))
    base_by_name = {str(step.get("name", f"step-{index + 1}")): step for index, step in enumerate(base_steps)}
    candidate_by_name = {str(step.get("name", f"step-{index + 1}")): step for index, step in enumerate(candidate_steps)}
    features: set[str] = {"mutation-type:" + variant.mutation_type}
    targets: set[str] = set()

    for name, original in base_by_name.items():
        changed = candidate_by_name.get(name)
        if changed is None:
            targets.add(name)
            features.add(f"step-removed:{name}:{original.get('method', '?')}:{original.get('path', '')}")
            continue
        if original.get("method") != changed.get("method") or original.get("path") != changed.get("path"):
            targets.add(name)
            features.add(f"operation:{name}:{changed.get('method', '?')}:{changed.get('path', '')}")
        if original.get("capture", {}) != changed.get("capture", {}):
            targets.add(name)
            features.add(f"capture:{name}:{_sha256_text(_canonical(changed.get('capture', {})))[:12]}")
        original_body_present = "body" in original
        changed_body_present = "body" in changed
        try:
            body_changed = _canonical(original.get("body")) != _canonical(changed.get("body"))
        except (TypeError, ValueError, RecursionError):
            body_changed = original.get("body") != changed.get("body")
        if body_changed or original_body_present != changed_body_present:
            targets.add(name)
            for pointer, bucket, fingerprint in _walk_value_differences(
                original.get("body", None), changed.get("body", None)
            ):
                features.add(f"field:{name}:{pointer}:{bucket}:{fingerprint}")

    base_order = [str(step.get("name", f"step-{index + 1}")) for index, step in enumerate(base_steps)]
    candidate_order = [str(step.get("name", f"step-{index + 1}")) for index, step in enumerate(candidate_steps)]
    # Repeated steps are named from their origin; count them as a transition mutation on that origin.
    for candidate_name, step in candidate_by_name.items():
        if candidate_name in base_by_name:
            continue
        origin = next((name for name in base_order if candidate_name.startswith(name[:105] + "-repeat-")), None)
        if origin is not None:
            targets.add(origin)
            features.add(f"transition-repeat:{origin}:{step.get('method', '?')}:{step.get('path', '')}")
        else:
            features.add(f"step-added:{step.get('method', '?')}:{step.get('path', '')}")

    common_order = [name for name in candidate_order if name in base_by_name]
    base_common_order = [name for name in base_order if name in candidate_by_name]
    if common_order != base_common_order:
        for index, name in enumerate(common_order):
            if index < len(base_common_order) and name != base_common_order[index]:
                targets.update((name, base_common_order[index]))
                features.add(f"order:{base_common_order[index]}->{name}")

    if not targets:
        targets.update(base_order)
    return features, targets



_SENSITIVE_FIELD_NAME_RE = re.compile(
    r"(?:pass(?:word)?|secret|token|authorization|cookie|session|credential|api[_-]?key)",
    re.IGNORECASE,
)



def _safe_display_pointer(path: tuple[str | int, ...]) -> str:
    """Display a mutation path without exposing sensitive-looking field names."""
    if not path:
        return "(root)"
    segments = []
    for item in path:
        segment = str(item)
        if _SENSITIVE_FIELD_NAME_RE.search(segment):
            segment = "<redacted-key>"
        else:
            segment = segment.replace("~", "~0").replace("/", "~1")
        segments.append(segment)
    return "/" + "/".join(segments)


