"""TwinCheck: evidence-first differential testing for software compatibility."""

from importlib.metadata import PackageNotFoundError, version as _distribution_version

try:
    __version__ = _distribution_version("twincheck")
except PackageNotFoundError:
    __version__ = "0.13.0"

from .api import (
    API_VERSION, API_REVISION, CONTRACT_SCHEMA_VERSION,
    CompatibilityContract, OutputContract,
    compare_commands, compare_http, compare_sequence, explore_sequence,
    infer_contract, replay_pack, contract_from_dict, load_contract,
    report_as_json, write_html_report, write_json_report, write_junit_report,
    write_github_summary, export_finding, build_agent_verdict,
)

__all__ = [
    "__version__", "API_VERSION", "API_REVISION", "CONTRACT_SCHEMA_VERSION",
    "CompatibilityContract", "OutputContract",
    "compare_commands", "compare_http", "compare_sequence", "explore_sequence",
    "infer_contract", "replay_pack", "contract_from_dict", "load_contract",
    "report_as_json", "write_html_report", "write_json_report", "write_junit_report",
    "write_github_summary", "export_finding", "build_agent_verdict",
]
