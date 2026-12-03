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


from .variants import SequenceVariant, _alternatives, _canonical, _leaf_values, _same_steps_digest, _set_nested, _sha256_text, _valid_variant, _variant_sequence, _TEMPLATE_RE
from .feedback import _safe_display_pointer, _variant_mutation_features

def _generate_adaptive_variants(
    sequence: Mapping[str, Any],
    feedback_steps: Sequence[Mapping[str, str]],
    *,
    seen_step_digests: set[str],
    max_new_cases: int,
) -> list[SequenceVariant]:
    """Generate bounded two-field mutations only after a novel observation.

    Feedback is value-free. A newly observed branch/transition at one named step
    targets the nearest later step whose JSON body has at least two literal
    scalar fields. This creates combinations outside the static single-field pool.
    """
    if max_new_cases <= 0:
        return []
    base = copy.deepcopy(dict(sequence))
    steps = list(base.get("steps", []))
    names = [str(step.get("name", f"step-{index + 1}")) for index, step in enumerate(steps)]
    generated: list[SequenceVariant] = []
    seen_feedback: set[tuple[str, str]] = set()

    for feedback in feedback_steps:
        trigger_name = str(feedback.get("step_name", ""))
        feedback_kind = str(feedback.get("kind", "observation"))
        marker = (trigger_name, feedback_kind)
        if marker in seen_feedback:
            continue
        seen_feedback.add(marker)
        if trigger_name not in names:
            continue
        trigger_index = names.index(trigger_name)

        target_index: int | None = None
        target_leaves: list[tuple[tuple[str | int, ...], Any]] = []
        for index in range(trigger_index + 1, len(steps)):
            candidate_step = steps[index]
            if "body" not in candidate_step:
                continue
            leaves = [
                (path, value)
                for path, value in _leaf_values(candidate_step["body"])
                if not (isinstance(value, str) and _TEMPLATE_RE.search(value))
            ]
            if len(leaves) >= 2:
                target_index, target_leaves = index, leaves
                break
        if target_index is None:
            continue

        target_name = names[target_index]
        for left_index in range(len(target_leaves)):
            left_path, left_value = target_leaves[left_index]
            left_alternatives = _alternatives(left_value)
            if not left_alternatives:
                continue
            for right_index in range(left_index + 1, len(target_leaves)):
                right_path, right_value = target_leaves[right_index]
                right_alternatives = _alternatives(right_value)
                if not right_alternatives:
                    continue
                left_pointer = _safe_display_pointer(left_path)
                right_pointer = _safe_display_pointer(right_path)
                reason = (
                    f"new {feedback_kind} at {trigger_name} guided paired boundary mutations "
                    f"at {target_name} ({left_pointer}, {right_pointer})"
                )
                for left_alternative in left_alternatives:
                    for right_alternative in right_alternatives:
                        candidate = copy.deepcopy(base)
                        body = copy.deepcopy(candidate["steps"][target_index]["body"])
                        body = _set_nested(body, left_path, left_alternative)
                        body = _set_nested(body, right_path, right_alternative)
                        candidate["steps"][target_index]["body"] = body
                        label = f"adaptive:{trigger_name}:{target_name}:{left_pointer}:{right_pointer}"
                        candidate = _variant_sequence(base, candidate["steps"], label)
                        if not _valid_variant(candidate):
                            continue
                        steps_digest = _same_steps_digest(candidate)
                        if steps_digest in seen_step_digests:
                            continue
                        seen_step_digests.add(steps_digest)
                        digest = _sha256_text(_canonical(candidate))
                        generated.append(
                            SequenceVariant(
                                candidate,
                                "adaptive_pair_boundary",
                                reason,
                                digest,
                                generation_reason=reason,
                            )
                        )
                        if len(generated) >= max_new_cases:
                            return generated
    return generated



def _select_next_variant(
    pending: list[SequenceVariant],
    *,
    base_sequence: Mapping[str, Any],
    attempted_features: set[str],
    category_counts: Mapping[str, int],
    step_interest: Mapping[str, int],
    tie_rank: Mapping[str, float],
) -> tuple[SequenceVariant | None, dict[str, Any]]:
    """Select the highest-scoring pending variant from accumulated execution feedback."""
    if not pending:
        return None, {"score": 0, "reasons": ["candidate queue empty"], "targets": [], "novel_mutation_features": 0}
    best_index = 0
    best_key: tuple[int, float] | None = None
    best_details: dict[str, Any] = {}
    for index, variant in enumerate(pending):
        features, targets = _variant_mutation_features(base_sequence, variant)
        new_features = features - attempted_features
        fresh_target_count = sum(min(3, max(0, step_interest.get(target, 0))) for target in targets)
        unseen_category_bonus = 5 if category_counts.get(variant.mutation_type, 0) == 0 else 0
        underrepresented_category_bonus = max(0, 3 - category_counts.get(variant.mutation_type, 0))
        score = min(12, len(new_features)) * 2 + fresh_target_count * 3 + unseen_category_bonus + underrepresented_category_bonus
        reasons: list[str] = []
        if new_features:
            reasons.append(f"{len(new_features)} unseen mutation feature(s)")
        if fresh_target_count:
            reasons.append(f"targets {len(targets)} step(s) with newly observed response branches")
        if unseen_category_bonus:
            reasons.append("mutation category not yet exercised")
        if not reasons:
            reasons.append("seeded tie-break among remaining candidates")
        key = (score, tie_rank.get(variant.sha256, 0.0))
        if best_key is None or key > best_key:
            best_index, best_key = index, key
            best_details = {
                "score": score,
                "reasons": reasons,
                "targets": sorted(targets),
                "novel_mutation_features": len(new_features),
                "mutation_features": sorted(features),
            }
    selected = pending.pop(best_index)
    return selected, best_details


