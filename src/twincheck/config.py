"""Strict TOML configuration loading for the TwinCheck run command."""
from __future__ import annotations
import tomllib
from pathlib import Path
from typing import Any

_ALLOWED_ROOT = {"targets", "contract", "http", "explore", "output"}
_ALLOWED_FIELDS = {
    "targets": {"reference", "candidate", "cwd"},
    "contract": {"file"},
    "http": {"reference_url", "candidate_url", "sequence", "reset_sequence", "schema",
             "method", "path", "headers", "response_headers", "namespace_header",
             "reference_reset_command", "candidate_reset_command"},
    "explore": {"enabled", "allow_side_effects", "cases", "seed", "repeat", "timeout",
                "max_output_bytes", "strategy", "mode", "minimize",
                "max_findings_to_minimize", "max_minimization_trials",
                "max_adaptive_candidates", "max_run_seconds"},
    "output": {"json", "junit", "html", "format", "github_summary"},
}


def load_config(path: str | Path | None = None) -> tuple[dict[str, Any], Path | None]:
    """Load explicit TOML config or auto-discover the working directory config."""
    source = Path(path) if path is not None else Path.cwd() / "twincheck.toml"
    if not source.exists():
        if path is None:
            return {}, None
        raise FileNotFoundError(f"TwinCheck config file not found: {source}")
    if source.stat().st_size > 1_000_000:
        raise ValueError("twincheck.toml exceeds the 1 MiB configuration limit")
    try:
        with source.open("rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"invalid twincheck.toml: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("twincheck.toml root must be a table")
    unknown = set(data) - _ALLOWED_ROOT
    if unknown:
        raise ValueError("unknown config section(s): " + ", ".join(sorted(unknown)))
    for section, fields in data.items():
        if not isinstance(fields, dict):
            raise ValueError(f"[{section}] must be a TOML table")
        extra = set(fields) - _ALLOWED_FIELDS[section]
        if extra:
            raise ValueError(f"unknown key(s) in [{section}]: " + ", ".join(sorted(extra)))
    targets = data.get("targets", {})
    if targets:
        for key in ("reference", "candidate"):
            if not isinstance(targets.get(key), str) or not targets[key].strip():
                raise ValueError(f"[targets].{key} must be a non-empty command string")
        if "cwd" in targets and not isinstance(targets["cwd"], str):
            raise ValueError("[targets].cwd must be a path string")
    http = data.get("http", {})
    if http:
        for key in ("reference_url", "candidate_url"):
            if not isinstance(http.get(key), str) or not http[key].strip():
                raise ValueError(f"[http].{key} must be a non-empty URL string")
        for key in ("sequence", "reset_sequence", "schema", "path", "method", "namespace_header",
                    "reference_reset_command", "candidate_reset_command"):
            if key in http and not isinstance(http[key], str):
                raise ValueError(f"[http].{key} must be a string")
        for key in ("headers", "response_headers"):
            if key in http and (not isinstance(http[key], list) or any(not isinstance(item, str) for item in http[key])):
                raise ValueError(f"[http].{key} must be an array of strings")
    if http.get("sequence") and not (http.get("reference_url") and http.get("candidate_url")):
        raise ValueError("[http].sequence requires reference_url and candidate_url")
    explore = data.get("explore", {})
    bool_keys = ("enabled", "allow_side_effects", "minimize")
    int_keys = ("cases", "seed", "repeat", "max_output_bytes", "max_findings_to_minimize",
                "max_minimization_trials", "max_adaptive_candidates")
    number_keys = ("timeout", "max_run_seconds")
    for key in bool_keys:
        if key in explore and not isinstance(explore[key], bool):
            raise ValueError(f"[explore].{key} must be a boolean")
    for key in int_keys:
        if key in explore and (type(explore[key]) is not int or explore[key] < 0):
            raise ValueError(f"[explore].{key} must be a non-negative integer")
    for key in number_keys:
        if key in explore and (isinstance(explore[key], bool) or not isinstance(explore[key], (int, float)) or explore[key] <= 0):
            raise ValueError(f"[explore].{key} must be a positive number")
    if "strategy" in explore and explore["strategy"] not in {"mixed", "text", "integer", "json"}:
        raise ValueError("[explore].strategy must be mixed, text, integer or json")
    if "mode" in explore and explore["mode"] not in {"static", "adaptive"}:
        raise ValueError("[explore].mode must be static or adaptive")
    if explore.get("enabled") and http.get("sequence") and not explore.get("allow_side_effects"):
        raise ValueError("[explore] stateful exploration requires allow_side_effects = true")
    if explore.get("enabled") and http.get("sequence") and not http.get("reset_sequence"):
        raise ValueError("[http].reset_sequence is required for stateful exploration")
    if not targets and not http:
        raise ValueError("config must contain either [targets] or [http]")
    output = data.get("output", {})
    for key in ("json", "junit", "html"):
        if key in output and not isinstance(output[key], str):
            raise ValueError(f"[output].{key} must be a file path string")
    if "github_summary" in output and not isinstance(output["github_summary"], bool):
        raise ValueError("[output].github_summary must be a boolean")
    if "format" in output and output["format"] not in {"text", "json"}:
        raise ValueError("[output].format must be text or json")
    if targets and http:
        raise ValueError("choose either [targets] or [http] in one config")
    return data, source
