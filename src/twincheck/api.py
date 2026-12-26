"""Supported, versioned Python API for TwinCheck."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from .contract import (
    CONTRACT_SCHEMA_VERSION, CompatibilityContract, OutputContract,
    contract_from_dict, load_contract,
)
from .engine import run_comparison
from .http_engine import run_http_comparison
from .stateful_http import run_http_sequence_comparison
from .stateful_explore import run_http_sequence_exploration
from .inference import infer_contract_from_samples
from .html_report import write_github_summary, write_html_report
from .exports import export_finding
from .agent_verification import build_agent_verdict
from .report import report_as_json, write_json_report, write_junit_report
from .packs import load_compatibility_pack
from .stateful_packs import load_stateful_sequence_pack

API_VERSION = 1
API_REVISION = "1.1"


def compare_commands(
    reference: str, candidate: str, *, cases: int = 100, seed: int = 0,
    strategy: str = "mixed", timeout: float = 5.0, cwd: str | None = None,
    corpus: str | None = None, minimize: bool = False,
    max_findings_to_minimize: int = 1, max_minimization_trials: int = 30,
    normalize_eol: bool = False, ignore_trailing_whitespace: bool = False,
    ignore_stderr: bool = False, ignore_exit_code: bool = False,
    repeat: int = 1, max_output_bytes: int = 1_000_000,
    contract: CompatibilityContract | None = None,
    input_cases: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Compare trusted local commands, optionally using a fixed input corpus."""
    return run_comparison(
        reference, candidate, cases=cases, seed=seed, strategy=strategy,
        timeout=timeout, cwd=cwd, corpus=corpus, minimize=minimize,
        max_minimize=max_findings_to_minimize,
        max_minimization_trials=max_minimization_trials,
        normalize_eol=normalize_eol,
        ignore_trailing_whitespace=ignore_trailing_whitespace,
        ignore_stderr=ignore_stderr, ignore_exit_code=ignore_exit_code,
        repeat=repeat, max_output_bytes=max_output_bytes,
        input_cases=input_cases, input_source="python-api-fixed-inputs" if input_cases is not None else None,
        contract=contract,
    )


def compare_http(
    reference_url: str, candidate_url: str, *, method: str, path: str,
    inputs: Sequence[str | Mapping[str, Any]], seed: int = 0,
    timeout: float = 5.0, repeat: int = 1,
    max_output_bytes: int = 1_000_000,
    request_headers: Sequence[tuple[str, str]] = (),
    response_headers: Sequence[str] = (),
    contract: CompatibilityContract | None = None,
) -> dict[str, Any]:
    """Compare local HTTP endpoints using a fixed sequence of JSON request bodies."""
    encoded = [value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
               for value in inputs]
    return run_http_comparison(
        reference_url=reference_url, candidate_url=candidate_url,
        method=method, path=path, inputs=encoded, seed=seed, timeout=timeout,
        repeat=repeat, max_output_bytes=max_output_bytes,
        request_headers=request_headers, response_headers=response_headers,
        contract=contract, requested_cases=len(inputs),
    )


def compare_sequence(
    reference_url: str, candidate_url: str, sequence: Mapping[str, Any], *,
    sequence_sha256: str | None = None, timeout: float = 5.0, repeat: int = 1,
    request_headers: Sequence[tuple[str, str]] = (),
    response_headers: Sequence[str] = (),
    contract: CompatibilityContract | None = None,
    reset_sequence: Mapping[str, Any] | None = None,
    reset_sequence_sha256: str | None = None,
    include_behavior_coverage: bool = False,
    namespace_header: str | None = None,
    reference_reset_command: str | None = None,
    candidate_reset_command: str | None = None,
) -> dict[str, Any]:
    """Compare a stateful multi-request local HTTP workflow."""

    canonical = json.dumps(sequence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = sequence_sha256 or hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return run_http_sequence_comparison(
        reference_url=reference_url, candidate_url=candidate_url, sequence=sequence,
        sequence_sha256=digest, timeout=timeout, repeat=repeat,
        request_headers=request_headers, response_headers=response_headers,
        contract=contract, reset_sequence=reset_sequence,
        reset_sequence_sha256=reset_sequence_sha256,
        include_behavior_coverage=include_behavior_coverage,
        namespace_header=namespace_header,
        reference_reset_command=reference_reset_command,
        candidate_reset_command=candidate_reset_command,
    )


def explore_sequence(
    reference_url: str, candidate_url: str, sequence: Mapping[str, Any],
    reset_sequence: Mapping[str, Any], *, seed: int = 0, max_cases: int = 40,
    timeout: float = 5.0, repeat: int = 1,
    request_headers: Sequence[tuple[str, str]] = (),
    response_headers: Sequence[str] = (),
    contract: CompatibilityContract | None = None,
    minimize: bool = False, max_findings_to_minimize: int = 3,
    max_minimization_trials: int = 30, mode: str = "static",
    max_adaptive_candidates: int = 8, max_run_seconds: float = 300.0,
    namespace_header: str | None = None,
    reference_reset_command: str | None = None,
    candidate_reset_command: str | None = None,
) -> dict[str, Any]:
    """Explore a resettable stateful workflow; only use trusted local services."""
    def digest(value: Mapping[str, Any]) -> str:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return run_http_sequence_exploration(
        reference_url=reference_url, candidate_url=candidate_url,
        sequence=sequence, sequence_sha256=digest(sequence),
        reset_sequence=reset_sequence, reset_sequence_sha256=digest(reset_sequence),
        seed=seed, max_cases=max_cases, timeout=timeout, repeat=repeat,
        request_headers=request_headers, response_headers=response_headers,
        contract=contract, minimize=minimize,
        max_findings_to_minimize=max_findings_to_minimize,
        max_minimization_trials=max_minimization_trials, mode=mode,
        max_adaptive_candidates=max_adaptive_candidates,
        max_run_seconds=max_run_seconds,
        namespace_header=namespace_header,
        reference_reset_command=reference_reset_command,
        candidate_reset_command=candidate_reset_command,
    )


def infer_contract(
    observations: Sequence[dict[str, Any]], *, name: str = "inferred-compatibility",
) -> tuple[CompatibilityContract, dict[str, Any]]:
    """Infer JSON value rules from repeated, user-supplied observations."""
    return infer_contract_from_samples(list(observations), name=name)


def replay_pack(
    pack_dir: str | Path, *,
    reference: str | None = None, candidate: str | None = None,
    reference_url: str | None = None, candidate_url: str | None = None,
    timeout: float = 5.0, repeat: int = 1,
    request_headers: Sequence[tuple[str, str]] = (),
    response_headers: Sequence[str] = (),
    namespace_header: str | None = None,
    reference_reset_command: str | None = None,
    candidate_reset_command: str | None = None,
) -> dict[str, Any]:
    """Replay a validated TwinCheck CLI pack or stateful HTTP sequence pack."""

    root = Path(pack_dir)
    manifest_path = root / "manifest.json"
    if not root.is_dir() or manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("pack_dir must contain a regular manifest.json file")
    if manifest_path.stat().st_size > 1_000_000:
        raise ValueError("pack manifest exceeds 1 MiB")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("pack manifest is not valid bounded UTF-8 JSON") from exc
    pack_type = manifest.get("pack_type") if isinstance(manifest, dict) else None
    if pack_type == "stateful-http-regression-pack":
        if not reference_url or not candidate_url:
            raise ValueError("stateful HTTP packs require reference_url and candidate_url")
        sequence, sequence_digest, reset, reset_digest, contract, _ = load_stateful_sequence_pack(root)
        return compare_sequence(
            reference_url, candidate_url, sequence,
            sequence_sha256=sequence_digest, timeout=timeout, repeat=repeat,
            request_headers=request_headers, response_headers=response_headers,
            contract=contract, reset_sequence=reset, reset_sequence_sha256=reset_digest,
            namespace_header=namespace_header,
            reference_reset_command=reference_reset_command,
            candidate_reset_command=candidate_reset_command,
        )
    if pack_type == "counterexample-regression-pack":
        if not reference or not candidate:
            raise ValueError("CLI packs require reference and candidate commands")
        inputs, contract, _ = load_compatibility_pack(root)
        return compare_commands(
            reference, candidate, cases=len(inputs), timeout=timeout, repeat=repeat,
            contract=contract, input_cases=inputs,
        )
    raise ValueError("unrecognized TwinCheck regression pack type")


__all__ = [
    "API_VERSION", "API_REVISION", "CONTRACT_SCHEMA_VERSION",
    "CompatibilityContract", "OutputContract", "compare_commands",
    "compare_http", "compare_sequence", "explore_sequence", "infer_contract",
    "replay_pack", "contract_from_dict", "load_contract",
    "report_as_json", "write_json_report", "write_junit_report",
    "write_html_report", "write_github_summary", "export_finding",
    "build_agent_verdict",
]
