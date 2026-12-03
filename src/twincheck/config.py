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
             "method", "path", "headers", "response_headers"},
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
    if bool(targets.get("reference")) != bool(targets.get("candidate")):
        raise ValueError("[targets] must define both reference and candidate")
    http = data.get("http", {})
    if bool(http.get("reference_url")) != bool(http.get("candidate_url")):
        raise ValueError("[http] must define both reference_url and candidate_url")
    if http.get("sequence") and not (http.get("reference_url") and http.get("candidate_url")):
        raise ValueError("[http].sequence requires reference_url and candidate_url")
    explore = data.get("explore", {})
    if explore.get("enabled") and http.get("sequence") and not explore.get("allow_side_effects"):
        raise ValueError("[explore] stateful exploration requires allow_side_effects = true")
    if not targets and not http:
        raise ValueError("config must contain either [targets] or [http]")
    if targets and http:
        raise ValueError("choose either [targets] or [http] in one config")
    return data, source
