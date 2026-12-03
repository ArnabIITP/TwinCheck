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
from .variants import SequenceVariant, _canonical, _MAX_EXPLORE_CASES, _MAX_MINIMIZATION_TRIALS, _same_steps_digest, _sha256_text, generate_sequence_variants
from .shrinker import _minimize_steps, _minimize_values, _preserves_target_failure, _target_failure
from .feedback import _variant_mutation_features, _safe_display_pointer
from .scheduler import _generate_adaptive_variants, _select_next_variant

def run_http_sequence_exploration(
    *,
    reference_url: str,
    candidate_url: str,
    sequence: Mapping[str, Any],
    sequence_sha256: str,
    reset_sequence: Mapping[str, Any],
    reset_sequence_sha256: str,
    seed: int = 0,
    max_cases: int = 40,
    timeout: float = 5.0,
    repeat: int = 1,
    max_output_bytes: int = 100_000,
    request_headers: Sequence[tuple[str, str]] = (),
    response_headers: Sequence[str] = (),
    contract: CompatibilityContract | None = None,
    minimize: bool = False,
    max_findings_to_minimize: int = 3,
    max_minimization_trials: int = 30,
    mode: str = "static",
    max_adaptive_candidates: int = 8,
    max_run_seconds: float = 300.0,
    namespace_header: str | None = None,
    reference_reset_command: str | None = None,
    candidate_reset_command: str | None = None,
) -> dict[str, Any]:
    """Explore resettable workflows in static or opt-in observation-driven mode."""
    variants = generate_sequence_variants(sequence, max_cases=max_cases, seed=seed)
    validate_sequence(dict(reset_sequence))
    for label, digest in (("sequence", sequence_sha256), ("reset sequence", reset_sequence_sha256)):
        if not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError(f"{label} SHA-256 must be a 64-character lowercase hexadecimal digest")
    if type(max_findings_to_minimize) is not int or not 0 <= max_findings_to_minimize <= 20:
        raise ValueError("max_findings_to_minimize must be between 0 and 20")
    if type(max_minimization_trials) is not int or not 1 <= max_minimization_trials <= _MAX_MINIMIZATION_TRIALS:
        raise ValueError(f"max_minimization_trials must be between 1 and {_MAX_MINIMIZATION_TRIALS}")
    if mode not in {"static", "adaptive"}:
        raise ValueError("mode must be 'static' or 'adaptive'")
    if type(max_adaptive_candidates) is not int or not 0 <= max_adaptive_candidates <= _MAX_EXPLORE_CASES:
        raise ValueError(f"max_adaptive_candidates must be between 0 and {_MAX_EXPLORE_CASES}")
    if type(max_run_seconds) not in {int, float} or not 1 <= max_run_seconds <= 3600:
        raise ValueError("max_run_seconds must be between 1 and 3600 seconds")

    contract = contract or CompatibilityContract(name="stateful-http-exploration-default", stdout=OutputContract(mode="json"))
    started = time.perf_counter()
    deadline = started + float(max_run_seconds)
    executions: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    minimized_count = 0
    minimization_trials_total = 0
    variants_with_differences = 0
    canonical_variants = [variant for variant in variants]
    adaptive_generated_records: list[dict[str, Any]] = []
    adaptive_seen_step_digests = {_same_steps_digest(item.sequence) for item in canonical_variants}
    stop_reason: str | None = None

    seen_response_branches: set[str] = set()
    seen_transitions: set[str] = set()
    seen_difference_signatures: set[str] = set()
    step_interest: dict[str, int] = {}
    attempted_mutation_features: set[str] = set()
    mutation_category_counts: dict[str, int] = {}
    tie_rng = random.Random(seed ^ 0x5A17C0DE)
    tie_rank = {item.sha256: tie_rng.random() for item in canonical_variants}
    coverage_by_case: list[dict[str, Any]] = []

    def run_candidate(candidate_sequence: dict[str, Any]) -> dict[str, Any]:
        remaining = deadline - time.perf_counter()
        if remaining < 0.001:
            return {"_budget_exhausted": True, "findings": [], "executions": []}
        request_count = max(
            1,
            repeat * (
                len(candidate_sequence.get("steps", []))
                + len(reset_sequence.get("steps", []))
                + (1 if "health" in reset_sequence else 0)
            ),
        )
        request_timeout = min(timeout, remaining / request_count)
        return run_http_sequence_comparison(
            reference_url=reference_url,
            candidate_url=candidate_url,
            sequence=candidate_sequence,
            sequence_sha256=_sha256_text(_canonical(candidate_sequence)),
            timeout=request_timeout,
            repeat=repeat,
            max_output_bytes=max_output_bytes,
            request_headers=request_headers,
            response_headers=response_headers,
            contract=contract,
            reset_sequence=reset_sequence,
            reset_sequence_sha256=reset_sequence_sha256,
            include_behavior_coverage=True,
            namespace_header=namespace_header,
            reference_reset_command=reference_reset_command,
            candidate_reset_command=candidate_reset_command,
        )

    if canonical_variants:
        variant: SequenceVariant | None = canonical_variants[0]
        pending = list(canonical_variants[1:])
        priority_details: dict[str, Any] = {
            "score": 0, "reasons": ["baseline always executes first"], "targets": [], "novel_mutation_features": 0
        }
    else:
        variant, pending, priority_details = None, [], {}
    case_index = 1

    while variant is not None and case_index <= max_cases:
        if time.perf_counter() >= deadline:
            stop_reason = "run_time_budget_exhausted"
            break
        case_report = run_candidate(variant.sequence)
        if case_report.get("_budget_exhausted"):
            stop_reason = "run_time_budget_exhausted"
            break
        case_execution = case_report["executions"][0]
        differences = list(case_execution.get("differences", []))
        digest = variant.sha256
        coverage_raw = case_report.get("behavior_coverage", {})
        new_branches: list[dict[str, Any]] = []
        new_transitions: list[dict[str, Any]] = []
        new_difference_signatures: list[dict[str, Any]] = []

        base_step_names = [str(step.get("name", f"step-{index + 1}")) for index, step in enumerate(sequence.get("steps", []))]

        def normalize_step_name(name: str) -> str:
            for base_name in base_step_names:
                if name == base_name or name.startswith(base_name + "-repeat-"):
                    return base_name
            return name

        for branch in coverage_raw.get("response_branches", []):
            step_name = str(branch.get("step_name", "unnamed"))
            for side in ("reference", "candidate"):
                signature = str(branch.get(f"{side}_signature", ""))
                target_name = normalize_step_name(step_name)
                feature = f"{target_name}:{side}:{signature}"
                if signature and feature not in seen_response_branches:
                    seen_response_branches.add(feature)
                    new_branches.append({"step_name": target_name, "side": side, "signature": signature})
                    step_interest[target_name] = step_interest.get(target_name, 0) + 1
            categories = sorted({str(value) for value in branch.get("differences", [])})
            if categories:
                target_name = normalize_step_name(step_name)
                diff_feature = f"{target_name}:{','.join(categories)}"
                if diff_feature not in seen_difference_signatures:
                    seen_difference_signatures.add(diff_feature)
                    new_difference_signatures.append({"step_name": target_name, "categories": categories})
                    step_interest[target_name] = step_interest.get(target_name, 0) + 2

        for transition in coverage_raw.get("transitions", []):
            step_name = str(transition.get("step_name", "unnamed"))
            side = str(transition.get("side", "unknown"))
            signature = str(transition.get("signature", ""))
            target_name = normalize_step_name(step_name)
            feature = f"{target_name}:{side}:{signature}"
            if signature and feature not in seen_transitions:
                seen_transitions.add(feature)
                new_transitions.append({"step_name": target_name, "side": side, "signature": signature})
                step_interest[target_name] = step_interest.get(target_name, 0) + 1

        mutation_features, mutation_targets = _variant_mutation_features(sequence, variant)
        execution = {
            "case_index": case_index,
            "input_sha256": digest,
            "differences": differences,
            "sequence_name": variant.sequence.get("name"),
            "sequence_step_count": len(variant.sequence["steps"]),
            "mutation_type": variant.mutation_type,
            "mutation_description": variant.description,
            "priority_score": int(priority_details.get("score", 0)),
            "priority_reasons": list(priority_details.get("reasons", [])),
            "priority_targets": list(priority_details.get("targets", [])),
            "generation_reason": variant.generation_reason,
            "novel_mutation_features_at_schedule": int(priority_details.get("novel_mutation_features", 0)),
            "new_response_branch_count": len(new_branches),
            "new_transition_count": len(new_transitions),
            "new_difference_signature_count": len(new_difference_signatures),
        }
        executions.append(execution)
        coverage_by_case.append({
            "case_index": case_index,
            "new_response_branches": new_branches,
            "new_transitions": new_transitions,
            "new_difference_signatures": new_difference_signatures,
        })
        attempted_mutation_features.update(mutation_features)
        mutation_category_counts[variant.mutation_type] = mutation_category_counts.get(variant.mutation_type, 0) + 1

        if case_report["findings"]:
            variants_with_differences += 1
            finding = copy.deepcopy(case_report["findings"][0])
            finding["case_index"] = case_index
            finding["input_sha256"] = digest
            finding["input"] = _canonical(variant.sequence)
            finding["sequence_definition"] = copy.deepcopy(variant.sequence)
            finding["sequence_file_sha256"] = sequence_sha256
            finding["source_sequence_sha256"] = sequence_sha256
            finding["exploration_variant_sha256"] = digest
            finding["sequence_canonical_sha256"] = _sha256_text(_canonical(variant.sequence))
            finding["mutation_type"] = variant.mutation_type
            finding["mutation_description"] = variant.description
            finding["exploration_case_index"] = case_index
            finding["minimized"] = False
            finding["minimization_trials"] = 0
            finding["minimization_limit_reached"] = False

            target = _target_failure(finding)
            if minimize and minimized_count < max_findings_to_minimize and target:
                target_name, target_categories = target
                step_budget = max(1, (max_minimization_trials * 2) // 3)
                step_minimized, step_trials, step_budget_hit = _minimize_steps(
                    variant.sequence,
                    target_name=target_name,
                    target_categories=target_categories,
                    run_candidate=run_candidate,
                    trial_budget=step_budget,
                )
                remaining_budget = max(0, max_minimization_trials - step_trials)
                value_minimized, value_trials, value_budget_hit = _minimize_values(
                    step_minimized,
                    target_name=target_name,
                    target_categories=target_categories,
                    run_candidate=run_candidate,
                    trial_budget=remaining_budget,
                )
                trials = step_trials + value_trials
                budget_hit = (step_budget_hit and remaining_budget == 0) or (
                    value_budget_hit and trials >= max_minimization_trials
                )
                minimization_trials_total += trials
                finding["minimization_trials"] = trials
                finding["minimization_limit_reached"] = budget_hit
                finding["minimization_phase_trials"] = {
                    "step_deletion": step_trials,
                    "json_body_shrinking": value_trials,
                    "step_phase_budget": step_budget,
                }

                original_step_digest = _same_steps_digest(variant.sequence)
                minimized_step_digest = _same_steps_digest(value_minimized)
                if minimized_step_digest != original_step_digest:
                    minimized_report = run_candidate(value_minimized)
                    if not minimized_report.get("_budget_exhausted") and minimized_report["findings"] and _preserves_target_failure(
                        minimized_report, target_name, target_categories
                    ):
                        original_steps_by_name = {
                            str(item.get("name", f"step-{index + 1}")): item
                            for index, item in enumerate(variant.sequence["steps"])
                        }
                        minimized_steps_by_name = {
                            str(item.get("name", f"step-{index + 1}")): item
                            for index, item in enumerate(value_minimized["steps"])
                        }
                        bodies_shrunk = any(
                            name in minimized_steps_by_name
                            and _canonical(original_step.get("body")) != _canonical(minimized_steps_by_name[name].get("body"))
                            for name, original_step in original_steps_by_name.items()
                        )
                        finding["original_sequence_definition"] = copy.deepcopy(variant.sequence)
                        finding["original_sequence_canonical_sha256"] = _sha256_text(_canonical(variant.sequence))
                        finding["sequence_definition"] = value_minimized
                        finding["sequence_name"] = value_minimized.get("name")
                        finding["sequence_canonical_sha256"] = _sha256_text(_canonical(value_minimized))
                        finding["input"] = _canonical(value_minimized)
                        finding["input_sha256"] = _sha256_text(finding["input"])
                        finding["step_results"] = minimized_report["findings"][0]["step_results"]
                        finding["differences"] = minimized_report["findings"][0]["differences"]
                        finding["minimized"] = True
                        finding["minimization"] = {
                            "step_count_before": len(variant.sequence["steps"]),
                            "step_count_after": len(value_minimized["steps"]),
                            "request_bodies_shrunk": bodies_shrunk,
                            "strategy": "step deletion followed by JSON body structural/scalar shrinking",
                        }
                        minimized_count += 1
                else:
                    finding["minimization_target_step"] = target_name
            findings.append(finding)

        if mode == "adaptive" and len(adaptive_generated_records) < max_adaptive_candidates:
            feedback_steps: list[dict[str, str]] = []
            seen_feedback_for_case: set[tuple[str, str]] = set()
            for observation in new_branches:
                key = (str(observation.get("step_name", "")), "response-branch")
                if key not in seen_feedback_for_case:
                    seen_feedback_for_case.add(key)
                    feedback_steps.append({"step_name": key[0], "kind": key[1]})
            for observation in new_transitions:
                key = (str(observation.get("step_name", "")), "adjacent-transition")
                if key not in seen_feedback_for_case:
                    seen_feedback_for_case.add(key)
                    feedback_steps.append({"step_name": key[0], "kind": key[1]})
            for observation in new_difference_signatures:
                key = (str(observation.get("step_name", "")), "difference-signature")
                if key not in seen_feedback_for_case:
                    seen_feedback_for_case.add(key)
                    feedback_steps.append({"step_name": key[0], "kind": key[1]})
            remaining_adaptive = max_adaptive_candidates - len(adaptive_generated_records)
            new_candidates = _generate_adaptive_variants(
                sequence,
                feedback_steps,
                seen_step_digests=adaptive_seen_step_digests,
                max_new_cases=remaining_adaptive,
            )
            for new_candidate in new_candidates:
                pending.append(new_candidate)
                tie_digest = _sha256_text(f"{seed}:{new_candidate.sha256}")
                tie_rank[new_candidate.sha256] = int(tie_digest[:13], 16) / float(16**13 - 1)
                adaptive_generated_records.append({
                    "candidate_sha256": new_candidate.sha256,
                    "mutation_type": new_candidate.mutation_type,
                    "generation_reason": new_candidate.generation_reason,
                })

        variant, priority_details = _select_next_variant(
            pending,
            base_sequence=sequence,
            attempted_features=attempted_mutation_features,
            category_counts=mutation_category_counts,
            step_interest=step_interest,
            tie_rank=tie_rank,
        )
        case_index += 1
    elapsed = time.perf_counter() - started
    if stop_reason is None:
        if case_index > max_cases and variant is not None:
            stop_reason = "case_budget_exhausted"
        elif variant is None:
            stop_reason = "candidate_pool_exhausted"
        else:
            stop_reason = "run_time_budget_exhausted"
    canonical_base = _canonical(sequence)
    report = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "tool": "TwinCheck",
        "tool_version": __version__,
        "reference_command": f"HTTP EXPLORE {reference_url}",
        "candidate_command": f"HTTP EXPLORE {candidate_url}",
        "strategy": "stateful-http-exploration",
        "seed": seed,
        "repeat": repeat,
        "max_output_bytes": max_output_bytes,
        "working_directory": None,
        "compatibility_contract": contract.to_dict(),
        "compatibility_contract_sha256": contract.sha256,
        "comparison_policy": {"status": True, "json_body": True, "content_type": True},
        "input_source": "stateful-http-exploration",
        "sequence": {
            "name": sequence.get("name", "unnamed-sequence"),
            "schema_version": sequence.get("schema_version", 1),
            "step_count": len(sequence["steps"]),
            "source_sha256": sequence_sha256,
            "canonical_sha256": _sha256_text(canonical_base),
            "definition_included_in_findings": True,
        },
        "state_reset": {
            "enabled": True,
            "sequence_sha256": reset_sequence_sha256,
            "canonical_sha256": _sha256_text(_canonical(reset_sequence)),
            "sequence_definition": copy.deepcopy(dict(reset_sequence)),
            "performed_before_each_variant_and_minimization_trial": True,
            "reset_responses_recorded": False,
            "health_check": {
                "configured": "health" in reset_sequence,
                "verification_mode": "explicit-json-pointer-assertions" if "health" in reset_sequence else "status-only",
                "verified_before_each_variant": "health" in reset_sequence,
                "verified_before_each_minimization_trial": "health" in reset_sequence,
                "assertion_pointers": [item["pointer"] for item in reset_sequence["health"]["assertions"]] if "health" in reset_sequence else [],
            },
        },
        "exploration": {
            "algorithm_version": 3 if mode == "adaptive" else 2,
            "mode": mode,
            "scheduler": (
                "observation-driven generation plus feedback-guided priority queue"
                if mode == "adaptive"
                else "feedback-guided priority queue over a bounded seeded candidate pool"
            ),
            "candidate_count": len(canonical_variants) + len(adaptive_generated_records),
            "pre_generated_candidate_count": len(canonical_variants),
            "adaptive_generated_count": len(adaptive_generated_records),
            "adaptive_executed_count": sum(1 for item in executions if item["mutation_type"] == "adaptive_pair_boundary"),
            "adaptive_generated_candidates": adaptive_generated_records,
            "max_adaptive_candidates": max_adaptive_candidates if mode == "adaptive" else 0,
            "max_run_seconds": max_run_seconds,
            "stop_reason": stop_reason,
            "seed": seed,
            "mutation_types": sorted(set(item.mutation_type for item in canonical_variants) | {str(item["mutation_type"]) for item in adaptive_generated_records}),
            "mutations": [
                {
                    "case_index": item["case_index"],
                    "type": item["mutation_type"],
                    "description": item["mutation_description"],
                    "generation_reason": item["generation_reason"],
                    "selection_reasons": item["priority_reasons"],
                }
                for item in executions
            ],
            "minimization_enabled": minimize,
            "max_findings_to_minimize": max_findings_to_minimize if minimize else 0,
            "max_minimization_trials": max_minimization_trials if minimize else 0,
            "minimization_trials_total": minimization_trials_total,
            "minimization_strategy": "step deletion followed by JSON body structural/scalar shrinking",
            "mutation_category_counts": dict(sorted(mutation_category_counts.items())),
            "step_interest": dict(sorted(step_interest.items())),
            "coverage_summary": {
                "unique_response_branches": len(seen_response_branches),
                "unique_adjacent_transitions": len(seen_transitions),
                "unique_difference_signatures": len(seen_difference_signatures),
            },
            "coverage_by_case": coverage_by_case,
        },
        "http_adapter": {
            "mode": "stateful-http-exploration",
            "cookies_persist_within_each_target_sequence": True,
            "cookie_jars_shared_between_targets": False,
            "request_header_values_recorded": False,
            "remote_hosts_allowed": False,
            "redirects_followed": False,
        },
        "cases_requested": max_cases,
        "cases_executed": len(executions),
        "timeout_seconds": timeout,
        "minimization_enabled": minimize,
        "executions": executions,
        "elapsed_seconds": round(elapsed, 6),
        "findings": findings,
        "summary": {
            "differences_found": len(findings),
            "cases_with_differences": variants_with_differences,
            "minimized_findings": minimized_count,
            "unstable_reference_findings": sum(1 for item in findings if "reference_unstable" in item["differences"]),
            "unstable_candidate_findings": sum(1 for item in findings if "candidate_unstable" in item["differences"]),
            "truncated_output_findings": sum(1 for item in findings if "output_truncated" in item["differences"]),
            "output_limit_findings": sum(1 for item in findings if "output_limit_exceeded" in item["differences"]),
            "invalid_json_findings": sum(1 for item in findings if any(str(value).endswith("_invalid_json") for value in item["differences"])),
            "steps_with_differences": sum(
                1 for finding in findings for step in finding.get("step_results", []) if step.get("differences")
            ),
        },
        "limitations": [
            "Exploration is deterministic for a given sequence, seed, and version, but mutates request values and sequence structure only within the documented mutation strategy.",
            "A user-provided reset sequence is required and is executed before every variant and minimization trial; this is only as reliable as the service's reset implementation.",
            "Only adjacent steps without direct capture dependencies are reordered; stateful semantics outside capture dependencies cannot be inferred statically.",
            "Static mode ranks a bounded pre-generated mutation pool. Adaptive mode may generate bounded paired scalar-boundary candidates from novel value-free response-branch, transition, or difference-signature observations; it is not a general learned state machine.",
            "Adaptive candidate schedules are deterministic for the same algorithm version, seed, input sequence, contract, and budgets when the targets produce the same observations.",
            "The wall-clock budget prevents new candidate and minimization trials from starting after the deadline; an in-flight workflow may finish, bounded by per-request timeouts and sequence/repeat limits.",
            "Coverage uses value-free hashes of response status/content type/body shape and adjacent response transitions; it is not source-code branch coverage.",
            "Minimization removes steps, then tries smaller JSON bodies/scalar values while preserving a selected difference category at the same named step.",
            "Only loopback targets are allowed. TwinCheck is not a sandbox and explored requests may create, update, or delete local data.",
        ],
    }
    return report

