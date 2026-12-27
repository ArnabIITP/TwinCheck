"""Command-line interface for TwinCheck."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .engine import run_comparison
from .contract import contract_from_dict, load_contract
from .packs import export_cases_from_report, load_compatibility_pack
from .stateful_packs import export_stateful_sequence_pack, load_stateful_sequence_pack
from .schema import generate_schema_inputs, load_json_schema
from .http_engine import parse_request_headers, run_http_comparison
from .stateful_http import load_sequence, run_http_sequence_comparison, validate_sequence
from .stateful_explore import run_http_sequence_exploration
from .generators import STRATEGIES
from .report import print_summary, report_as_json, write_junit_report, write_json_report
from .html_report import write_github_summary, write_html_report
from .demo import run_demo
from .agent_verification import build_agent_verdict
from .mcp_server import run_mcp_server
from .inference import infer_contract_from_samples
from .runner import parse_command, run_program
from .config import load_config
from .http.recorder import record_http_session
from .imports import init_from_openapi, import_har
from .exports import export_finding


def _add_process_options(parser: argparse.ArgumentParser, *, required: bool = True) -> None:
    parser.add_argument("--reference", required=required, help="reference program command")
    parser.add_argument("--candidate", required=required, help="candidate program command under test")
    parser.add_argument("--timeout", type=float, default=5.0, help="timeout per process, in seconds (default: 5)")
    parser.add_argument("--repeat", type=int, default=1, help="run each target this many times per input to detect observable instability (default: 1)")
    parser.add_argument("--max-output-bytes", type=int, default=1_000_000, help="maximum retained bytes per output stream and process (default: 1000000)")
    parser.add_argument("--cwd", help="working directory for both programs")
    parser.add_argument("--normalize-eol", action="store_true", help="treat CRLF and CR as LF in outputs")
    parser.add_argument("--ignore-trailing-whitespace", action="store_true", help="ignore spaces/tabs at line ends")
    parser.add_argument("--ignore-stderr", action="store_true", help="do not compare standard error")
    parser.add_argument("--ignore-exit-code", action="store_true", help="do not compare process exit codes")
    parser.add_argument("--output", help="write a machine-readable JSON report to this path")
    parser.add_argument("--junit", help="write a JUnit XML report to this path for CI ingestion")
    parser.add_argument("--format", choices=("text", "json"), default="text", help="console output format")
    parser.add_argument("--contract", help="JSON compatibility contract file controlling semantic output comparison")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="twincheck",
        description="Find and reproduce behavioral differences between two command-line programs.",
        epilog=(
            "Commands are parsed without a shell. By default, each input is sent to stdin; "
            "use {input} in an argument to pass the input as an argv value. "
            "Only execute trusted target programs: TwinCheck is not a sandbox."
        ),
    )
    parser.add_argument("--version", action="version", version=f"TwinCheck {__version__}")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    compare = subparsers.add_parser("compare", help="generate inputs and compare two implementations")
    _add_process_options(compare)
    compare.add_argument("--cases", type=int, default=100, help="number of unique inputs to run (default: 100)")
    compare.add_argument("--seed", type=int, default=0, help="random seed for reproducible input generation")
    compare.add_argument("--strategy", choices=STRATEGIES, default="mixed", help="input generation strategy")
    compare.add_argument("--corpus", help="directory of UTF-8 input files to try before generated inputs")
    compare.add_argument("--schema", help="generate JSON request/input samples from a local JSON Schema file (incompatible with --corpus)")
    compare.add_argument("--minimize", action="store_true", help="shrink stable failing inputs using bounded delta debugging")
    compare.add_argument("--max-minimize", type=int, default=1, help="maximum findings to minimize (default: 1)")
    compare.add_argument("--max-minimization-trials", type=int, default=30, help="trial budget per minimized finding (default: 30)")


    http_compare = subparsers.add_parser(
        "compare-http",
        help="compare two local HTTP implementations with schema-generated JSON request bodies",
        description=(
            "Send the same schema-generated JSON request bodies to two loopback HTTP services and "
            "compare status, selected response headers, and response bodies. Remote hosts are rejected."
        ),
    )
    http_compare.add_argument("--reference-url", required=True, help="reference origin, e.g. http://127.0.0.1:8001")
    http_compare.add_argument("--candidate-url", required=True, help="candidate origin, e.g. http://127.0.0.1:8002")
    http_compare.add_argument("--schema", required=True, help="local JSON Schema describing request bodies")
    http_compare.add_argument("--method", choices=("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"), default="POST", help="HTTP method (default: POST)")
    http_compare.add_argument("--path", default="/", help="fixed path and optional query string (default: /)")
    http_compare.add_argument("--header", action="append", default=[], metavar="NAME: VALUE", help="request header; may be repeated, values are not recorded in reports")
    http_compare.add_argument("--response-header", action="append", default=[], metavar="NAME", help="additional response header to compare (content-type is always compared)")
    http_compare.add_argument("--cases", type=int, default=100, help="number of unique generated requests to try (default: 100)")
    http_compare.add_argument("--seed", type=int, default=0, help="random seed for reproducible input generation")
    http_compare.add_argument("--timeout", type=float, default=5.0, help="timeout per HTTP request, in seconds (default: 5)")
    http_compare.add_argument("--repeat", type=int, default=1, help="repeat each request to detect observable instability (default: 1)")
    http_compare.add_argument("--max-output-bytes", type=int, default=1_000_000, help="maximum retained bytes per response observation (default: 1000000)")
    http_compare.add_argument("--output", help="write a machine-readable JSON report to this path")
    http_compare.add_argument("--junit", help="write a JUnit XML report to this path for CI ingestion")
    http_compare.add_argument("--format", choices=("text", "json"), default="text", help="console output format")
    http_compare.add_argument("--contract", help="JSON compatibility contract file controlling semantic response comparison")

    sequence_compare = subparsers.add_parser(
        "compare-http-sequence",
        help="compare two local APIs across the same stateful request sequence",
        description=(
            "Execute a user-authored sequence of HTTP requests against two loopback services. "
            "Captured JSON values can be reused in later paths and bodies; cookies persist independently per service."
        ),
    )
    sequence_compare.add_argument("--reference-url", required=True, help="reference origin, e.g. http://127.0.0.1:8001")
    sequence_compare.add_argument("--candidate-url", required=True, help="candidate origin, e.g. http://127.0.0.1:8002")
    sequence_compare.add_argument("--sequence", required=True, help="stateful sequence definition JSON file")
    sequence_compare.add_argument("--reset-sequence", help="optional reset workflow; may embed a read-only health contract to verify state after each reset")
    sequence_compare.add_argument("--namespace-header", help="add a deterministic per-repeat namespace header shared by both targets")
    sequence_compare.add_argument("--reference-reset-command", help="trusted command run before each repeat for the reference target; parsed without a shell")
    sequence_compare.add_argument("--candidate-reset-command", help="trusted command run before each repeat for the candidate target; parsed without a shell")
    sequence_compare.add_argument("--header", action="append", default=[], metavar="NAME: VALUE", help="request header for every step; values are not recorded in reports")
    sequence_compare.add_argument("--response-header", action="append", default=[], metavar="NAME", help="additional response header to compare (content-type is always compared)")
    sequence_compare.add_argument("--timeout", type=float, default=5.0, help="timeout per HTTP request, in seconds (default: 5)")
    sequence_compare.add_argument("--repeat", type=int, default=1, help="run the complete sequence this many times, from fresh cookie jars (1-5)")
    sequence_compare.add_argument("--max-output-bytes", type=int, default=100_000, help="maximum retained bytes per response observation (default/max: 100000)")
    sequence_compare.add_argument("--output", help="write a machine-readable JSON evidence report to this path")
    sequence_compare.add_argument("--junit", help="write JUnit XML for CI ingestion")
    sequence_compare.add_argument("--format", choices=("text", "json"), default="text", help="console output format")
    sequence_compare.add_argument("--contract", help="JSON compatibility contract file controlling semantic response comparison")

    sequence_explore = subparsers.add_parser(
        "explore-http-sequence",
        help="mutate and minimize stateful API workflows using a reset endpoint",
        description=(
            "Generate deterministic request-value, adjacent-order, step-removal, and step-repeat variants. "
            "A user-authored reset workflow is required and executed before every case and minimization trial. "
            "This mutates local service state and requires --allow-side-effects."
        ),
    )
    sequence_explore.add_argument("--reference-url", required=True, help="reference origin, e.g. http://127.0.0.1:8001")
    sequence_explore.add_argument("--candidate-url", required=True, help="candidate origin, e.g. http://127.0.0.1:8002")
    sequence_explore.add_argument("--sequence", required=True, help="base stateful workflow definition JSON file")
    sequence_explore.add_argument("--reset-sequence", required=True, help="reset workflow run before every test; embed a health contract to verify state beyond HTTP status")
    sequence_explore.add_argument("--namespace-header", help="add a deterministic per-repeat namespace header shared by both targets")
    sequence_explore.add_argument("--reference-reset-command", help="trusted command run before every case for the reference target")
    sequence_explore.add_argument("--candidate-reset-command", help="trusted command run before every case for the candidate target")
    sequence_explore.add_argument("--allow-side-effects", action="store_true", help="acknowledge that exploration sends repeated state-changing requests to local services")
    sequence_explore.add_argument("--header", action="append", default=[], metavar="NAME: VALUE", help="request header for every step; values are not recorded in reports")
    sequence_explore.add_argument("--response-header", action="append", default=[], metavar="NAME", help="additional response header to compare")
    sequence_explore.add_argument("--cases", type=int, default=40, help="maximum workflow variants including the baseline (1-200, default: 40)")
    sequence_explore.add_argument("--seed", type=int, default=0, help="seed for reproducibly ordering generated variants")
    sequence_explore.add_argument("--timeout", type=float, default=5.0, help="timeout per HTTP request")
    sequence_explore.add_argument("--repeat", type=int, default=1, help="repeat each workflow independently after reset (1-5)")
    sequence_explore.add_argument("--max-output-bytes", type=int, default=100_000, help="maximum retained bytes per response observation (maximum: 100000)")
    sequence_explore.add_argument("--contract", help="JSON compatibility contract file")
    sequence_explore.add_argument("--minimize", action="store_true", help="reduce up to three failing workflows by deleting steps and shrinking JSON request bodies while preserving the same mismatch")
    sequence_explore.add_argument("--max-findings-to-minimize", type=int, default=3, help="maximum findings to minimize (0-20, default: 3)")
    sequence_explore.add_argument("--max-minimization-trials", type=int, default=30, help="maximum reset-backed minimization trials per finding (1-200, default: 30)")
    sequence_explore.add_argument("--mode", choices=("static", "adaptive"), default="static", help="exploration algorithm: static seeded pool (default) or opt-in observation-driven generation")
    sequence_explore.add_argument("--max-adaptive-candidates", type=int, default=8, help="maximum additional candidates generated from new observations in adaptive mode (0-200, default: 8)")
    sequence_explore.add_argument("--max-run-seconds", type=float, default=300, help="wall-clock budget for starting cases and minimization trials (1-3600, default: 300)")
    sequence_explore.add_argument("--output", help="write a machine-readable JSON evidence report to this path")
    sequence_explore.add_argument("--junit", help="write JUnit XML for CI ingestion")
    sequence_explore.add_argument("--format", choices=("text", "json"), default="text", help="console output format")

    sequence_replay = subparsers.add_parser(
        "replay-http-sequence",
        help="replay a stateful HTTP sequence saved in a TwinCheck evidence report",
        description=(
            "Re-run an explicitly selected saved workflow against two explicitly supplied loopback origins. "
            "Requires --allow-side-effects because request sequences can modify service state."
        ),
    )
    sequence_replay.add_argument("--report", required=True, help="TwinCheck stateful HTTP report with a saved finding")
    sequence_replay.add_argument("--finding", type=int, default=1, help="1-based finding number (default: 1)")
    sequence_replay.add_argument("--reset-sequence", help="optional reset workflow; if the report pins one, its canonical definition must match")
    sequence_replay.add_argument("--namespace-header", help="namespace every replay repeat with a shared request header")
    sequence_replay.add_argument("--reference-reset-command", help="trusted command run before each replay for the reference target")
    sequence_replay.add_argument("--candidate-reset-command", help="trusted command run before each replay for the candidate target")
    sequence_replay.add_argument("--reference-url", required=True, help="reference loopback origin")
    sequence_replay.add_argument("--candidate-url", required=True, help="candidate loopback origin")
    sequence_replay.add_argument("--allow-side-effects", action="store_true", help="acknowledge that replayed requests may create, update, or delete local data")
    sequence_replay.add_argument("--header", action="append", default=[], metavar="NAME: VALUE", help="request header for every step; values are not recorded in reports")
    sequence_replay.add_argument("--response-header", action="append", default=[], metavar="NAME", help="additional response header to compare")
    sequence_replay.add_argument("--timeout", type=float, default=5.0, help="timeout per HTTP request")
    sequence_replay.add_argument("--repeat", type=int, default=1, help="run the complete sequence this many times (1-5)")
    sequence_replay.add_argument("--max-output-bytes", type=int, default=100_000, help="maximum retained bytes per response observation (maximum: 100000)")
    sequence_replay.add_argument("--output", help="write a machine-readable JSON evidence report to this path")
    sequence_replay.add_argument("--junit", help="write JUnit XML for CI ingestion")
    sequence_replay.add_argument("--format", choices=("text", "json"), default="text", help="console output format")

    replay = subparsers.add_parser(
        "replay",
        help="re-run one finding's exact input from a TwinCheck JSON report",
        description=(
            "Re-execute one saved input using explicitly supplied target commands. "
            "Commands embedded in the report are never executed automatically."
        ),
    )
    _add_process_options(replay)
    replay.add_argument("--report", required=True, help="path to a TwinCheck JSON report")
    replay.add_argument("--finding", type=int, default=1, help="1-based finding number in the report (default: 1)")

    export_pack = subparsers.add_parser(
        "export-pack",
        help="export reported counterexamples and their contract as a portable regression pack",
    )
    export_pack.add_argument("--report", required=True, help="TwinCheck JSON report containing findings")
    export_pack.add_argument("--output", required=True, help="new directory to create for the pack; existing paths are never overwritten")

    replay_pack = subparsers.add_parser(
        "replay-pack",
        help="re-run every input in a contract-pinned counterexample regression pack",
    )
    _add_process_options(replay_pack)
    replay_pack.add_argument("--pack", required=True, help="counterexample regression pack directory")

    export_sequence_pack = subparsers.add_parser("export-http-sequence-pack", help="save one stateful HTTP finding as a portable regression pack")
    export_sequence_pack.add_argument("--report", required=True, help="TwinCheck stateful HTTP report with a finding")
    export_sequence_pack.add_argument("--finding", type=int, default=1, help="1-based finding number (default: 1)")
    export_sequence_pack.add_argument("--output", required=True, help="new directory to create; existing paths are never overwritten")

    replay_sequence_pack = subparsers.add_parser("replay-http-sequence-pack", help="replay a portable stateful HTTP regression pack against two loopback services")
    replay_sequence_pack.add_argument("--pack", required=True, help="stateful HTTP regression pack directory")
    replay_sequence_pack.add_argument("--reference-url", required=True, help="reference loopback origin")
    replay_sequence_pack.add_argument("--candidate-url", required=True, help="candidate loopback origin")
    replay_sequence_pack.add_argument("--allow-side-effects", action="store_true", help="acknowledge that the saved sequence may change local service state")
    replay_sequence_pack.add_argument("--namespace-header", help="namespace every replay repeat with a shared request header")
    replay_sequence_pack.add_argument("--reference-reset-command", help="trusted command run before each replay for the reference target")
    replay_sequence_pack.add_argument("--candidate-reset-command", help="trusted command run before each replay for the candidate target")
    replay_sequence_pack.add_argument("--header", action="append", default=[], metavar="NAME: VALUE", help="request header for every step; values are not stored")
    replay_sequence_pack.add_argument("--response-header", action="append", default=[], metavar="NAME", help="additional response header to compare")
    replay_sequence_pack.add_argument("--timeout", type=float, default=5.0, help="timeout per HTTP request")
    replay_sequence_pack.add_argument("--repeat", type=int, default=1, help="repeat the complete sequence after reset (1-5)")
    replay_sequence_pack.add_argument("--max-output-bytes", type=int, default=100_000, help="maximum retained bytes per response observation")
    replay_sequence_pack.add_argument("--output", help="write a machine-readable JSON evidence report")
    replay_sequence_pack.add_argument("--junit", help="write JUnit XML for CI ingestion")
    replay_sequence_pack.add_argument("--format", choices=("text", "json"), default="text", help="console output format")

    verify_parser = subparsers.add_parser("verify", help="summarize a TwinCheck report for a coding agent")
    verify_parser.add_argument("report", nargs="?", default="-", help="JSON report path; '-' reads standard input")
    verify_parser.add_argument("--agent-json", action="store_true", help="emit compact machine-readable verdict JSON")

    subparsers.add_parser("mcp", help="run the optional local MCP server over stdio")

    export_parser = subparsers.add_parser("export", help="export a finding as a standalone reproducer")
    export_parser.add_argument("--format", required=True, choices=("pytest", "curl", "markdown"))
    export_parser.add_argument("report", help="JSON report produced by TwinCheck")
    export_parser.add_argument("--output", required=True, help="output file for the reproducer")
    export_parser.add_argument("--finding", type=int, default=1, help="1-based finding number (default: 1)")

    run_config = subparsers.add_parser("run", help="run a comparison configured in twincheck.toml")
    run_config.add_argument("--config", help="TOML config path (auto-discovers ./twincheck.toml when omitted)")

    init_parser = subparsers.add_parser("init", help="generate TwinCheck files from an OpenAPI 3.x description")
    init_parser.add_argument("--openapi", required=True, help="local OpenAPI 3.x JSON or YAML file")
    init_parser.add_argument("--output-dir", default=".", help="directory for generated endpoint, sequence, schema and config files")

    import_parser = subparsers.add_parser("import", help="import supported traffic descriptions")
    import_commands = import_parser.add_subparsers(dest="import_command", required=True)
    import_har_parser = import_commands.add_parser("har", help="convert a local HAR archive to a redacted stateful sequence")
    import_har_parser.add_argument("har_file", help="HAR file to import")
    import_har_parser.add_argument("--output", default="har-sequence.json", help="generated stateful sequence path")
    import_har_parser.add_argument("--include-prefix", action="append", default=[], help="only import request paths starting with this prefix (repeatable)")
    import_har_parser.add_argument("--exclude-prefix", action="append", default=[], help="skip request paths starting with this prefix (repeatable)")
    import_har_parser.add_argument("--keep-static-assets", action="store_true", help="include static asset requests (JS, CSS, images, fonts) instead of filtering them")
    import_har_parser.add_argument("--redact-all-query", action="store_true", help="redact every query parameter value instead of only secret-bearing ones")
    import_har_parser.add_argument("--max-steps", type=int, default=25, help="maximum number of sequence steps to emit (1-25, default: 25)")

    record_parser = subparsers.add_parser("record", help="record local loopback HTTP traffic into a correlated stateful sequence")
    record_parser.add_argument("--target", required=True, help="local loopback origin to forward traffic to (e.g. http://127.0.0.1:8000)")
    record_parser.add_argument("--host", default="127.0.0.1", help="loopback bind host (127.0.0.1, localhost, or ::1)")
    record_parser.add_argument("--port", type=int, default=8080, help="local listen port (0 for an ephemeral port, default: 8080)")
    record_parser.add_argument("--output", default="recorded-sequence.json", help="generated stateful sequence path")
    record_parser.add_argument("--name", default="recorded-workflow", help="workflow name inside the generated sequence")
    record_parser.add_argument("--include-prefix", action="append", default=[], help="only record request paths starting with this prefix (repeatable)")
    record_parser.add_argument("--exclude-prefix", action="append", default=[], help="skip request paths starting with this prefix (repeatable)")
    record_parser.add_argument("--keep-static-assets", action="store_true", help="include static asset requests (JS, CSS, images, fonts) instead of filtering them")
    record_parser.add_argument("--redact-all-query", action="store_true", help="redact every query parameter value instead of only secret-bearing ones")
    record_parser.add_argument("--max-steps", type=int, default=25, help="maximum number of sequence steps to emit (1-25, default: 25)")
    record_parser.add_argument("--timeout", type=float, default=10.0, help="upstream loopback request timeout in seconds")
    record_parser.add_argument("--duration", type=float, default=None, help="stop recording automatically after this many seconds")
    record_parser.add_argument("--stop-after", type=int, default=None, help="stop recording automatically after this many eligible API exchanges")

    contract_parser = subparsers.add_parser("contract", help="infer or validate compatibility contracts")
    contract_commands = contract_parser.add_subparsers(dest="contract_command", required=True)
    infer = contract_commands.add_parser("infer", help="infer variable JSON pointers from repeated reference runs")
    infer.add_argument("--reference", required=True, help="reference command to execute repeatedly")
    infer.add_argument("--input", default=None, help="fixed UTF-8 stdin input for each run")
    infer.add_argument("--input-file", help="read fixed stdin input from a local file")
    infer.add_argument("--runs", type=int, default=3, help="number of identical reference executions (minimum 2, default 3)")
    infer.add_argument("--timeout", type=float, default=5.0, help="timeout per execution")
    infer.add_argument("--name", default="inferred-compatibility", help="name for the inferred contract")
    infer.add_argument("--output", default="compatibility-contract.json", help="contract output file")
    infer.add_argument("--samples-output", default="compatibility-contract.samples.json", help="reviewable sample evidence output")
    validate = contract_commands.add_parser("validate", help="validate a v1 or v2 compatibility contract")
    validate.add_argument("contract_file", help="local JSON compatibility contract")
    # Preferred noun-verb command surface. Legacy flat commands remain callable below,
    # but are hidden from top-level help and emit a deprecation notice.
    diff_parser = subparsers.add_parser("diff", help="compare CLI programs, HTTP endpoints, or stateful sequences")
    diff_commands = diff_parser.add_subparsers(dest="diff_command", required=True)

    diff_cli = diff_commands.add_parser("cli", help="differentially test two command-line programs")
    _add_process_options(diff_cli)
    diff_cli.add_argument("--cases", type=int, default=100)
    diff_cli.add_argument("--seed", type=int, default=0)
    diff_cli.add_argument("--strategy", choices=STRATEGIES, default="mixed")
    diff_cli.add_argument("--corpus")
    diff_cli.add_argument("--schema")
    diff_cli.add_argument("--minimize", action="store_true")
    diff_cli.add_argument("--max-minimize", type=int, default=1)
    diff_cli.add_argument("--max-minimization-trials", type=int, default=30)

    diff_http = diff_commands.add_parser("http", help="compare loopback HTTP endpoints with generated JSON requests")
    diff_http.add_argument("--reference-url", required=True)
    diff_http.add_argument("--candidate-url", required=True)
    diff_http.add_argument("--schema", required=True)
    diff_http.add_argument("--method", choices=("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"), default="POST")
    diff_http.add_argument("--path", default="/")
    diff_http.add_argument("--header", action="append", default=[])
    diff_http.add_argument("--response-header", action="append", default=[])
    diff_http.add_argument("--cases", type=int, default=100)
    diff_http.add_argument("--seed", type=int, default=0)
    diff_http.add_argument("--timeout", type=float, default=5.0)
    diff_http.add_argument("--repeat", type=int, default=1)
    diff_http.add_argument("--max-output-bytes", type=int, default=1_000_000)
    diff_http.add_argument("--output")
    diff_http.add_argument("--junit")
    diff_http.add_argument("--format", choices=("text", "json"), default="text")
    diff_http.add_argument("--contract")

    diff_sequence = diff_commands.add_parser("sequence", help="compare stateful HTTP request sequences")
    diff_sequence.add_argument("--reference-url", required=True)
    diff_sequence.add_argument("--candidate-url", required=True)
    diff_sequence.add_argument("--sequence", required=True)
    diff_sequence.add_argument("--reset-sequence")
    diff_sequence.add_argument("--namespace-header")
    diff_sequence.add_argument("--reference-reset-command")
    diff_sequence.add_argument("--candidate-reset-command")
    diff_sequence.add_argument("--header", action="append", default=[])
    diff_sequence.add_argument("--response-header", action="append", default=[])
    diff_sequence.add_argument("--timeout", type=float, default=5.0)
    diff_sequence.add_argument("--repeat", type=int, default=1)
    diff_sequence.add_argument("--max-output-bytes", type=int, default=100_000)
    diff_sequence.add_argument("--output")
    diff_sequence.add_argument("--junit")
    diff_sequence.add_argument("--format", choices=("text", "json"), default="text")
    diff_sequence.add_argument("--contract")

    explore_alias = subparsers.add_parser("explore", help="explore resettable stateful HTTP workflows")
    explore_alias.add_argument("--reference-url", required=True)
    explore_alias.add_argument("--candidate-url", required=True)
    explore_alias.add_argument("--sequence", required=True)
    explore_alias.add_argument("--reset-sequence", required=True)
    explore_alias.add_argument("--namespace-header")
    explore_alias.add_argument("--reference-reset-command")
    explore_alias.add_argument("--candidate-reset-command")
    explore_alias.add_argument("--allow-side-effects", action="store_true")
    explore_alias.add_argument("--header", action="append", default=[])
    explore_alias.add_argument("--response-header", action="append", default=[])
    explore_alias.add_argument("--cases", type=int, default=40)
    explore_alias.add_argument("--seed", type=int, default=0)
    explore_alias.add_argument("--timeout", type=float, default=5.0)
    explore_alias.add_argument("--repeat", type=int, default=1)
    explore_alias.add_argument("--max-output-bytes", type=int, default=100_000)
    explore_alias.add_argument("--contract")
    explore_alias.add_argument("--minimize", action="store_true")
    explore_alias.add_argument("--max-findings-to-minimize", type=int, default=3)
    explore_alias.add_argument("--max-minimization-trials", type=int, default=30)
    explore_alias.add_argument("--mode", choices=("static", "adaptive"), default="static")
    explore_alias.add_argument("--max-adaptive-candidates", type=int, default=8)
    explore_alias.add_argument("--max-run-seconds", type=float, default=300.0)
    explore_alias.add_argument("--output")
    explore_alias.add_argument("--junit")
    explore_alias.add_argument("--format", choices=("text", "json"), default="text")

    pack_parser = subparsers.add_parser("pack", help="export, replay, or convert regression packs")
    pack_commands = pack_parser.add_subparsers(dest="pack_command", required=True)
    pack_export = pack_commands.add_parser("export", help="export a CLI or HTTP counterexample pack")
    pack_export.add_argument("--kind", choices=("cli", "http"), default="cli")
    pack_export.add_argument("--report", required=True)
    pack_export.add_argument("--finding", type=int, default=1)
    pack_export.add_argument("--output", required=True)

    pack_replay = pack_commands.add_parser("replay", help="replay a CLI or stateful HTTP regression pack")
    pack_replay.add_argument("--kind", choices=("cli", "http"), default="cli")
    pack_replay.add_argument("--pack", required=True)
    _add_process_options(pack_replay, required=False)
    pack_replay.add_argument("--cases", type=int, default=100)
    pack_replay.add_argument("--seed", type=int, default=0)
    pack_replay.add_argument("--strategy", choices=STRATEGIES, default="mixed")
    pack_replay.add_argument("--corpus")
    pack_replay.add_argument("--reference-url")
    pack_replay.add_argument("--candidate-url")
    pack_replay.add_argument("--allow-side-effects", action="store_true")
    pack_replay.add_argument("--header", action="append", default=[])
    pack_replay.add_argument("--response-header", action="append", default=[])
    pack_replay.add_argument("--namespace-header")
    pack_replay.add_argument("--reference-reset-command")
    pack_replay.add_argument("--candidate-reset-command")
    pack_replay.set_defaults(max_output_bytes=100_000)

    for export_name, export_format in (("to-pytest", "pytest"), ("to-curl", "curl")):
        pack_convert = pack_commands.add_parser(export_name, help=f"export a standalone {export_format} reproducer")
        pack_convert.set_defaults(export_format=export_format)
        pack_convert.add_argument("report")
        pack_convert.add_argument("--output", required=True)
        pack_convert.add_argument("--finding", type=int, default=1)

    demo = subparsers.add_parser("demo", help="run a self-contained stateful HTTP regression demonstration")
    demo.add_argument("--seed", type=int, default=17, help="recorded demonstration seed (default: 17)")
    demo.add_argument("--output", help="write JSON evidence to this path")
    demo.add_argument("--junit", help="write JUnit XML to this path")
    demo.add_argument("--format", choices=("text", "json"), default="text", help="console output format")

    # Report presentation options are available consistently on all commands.
    for command_parser in subparsers.choices.values():
        command_parser.add_argument("--html", help="write a self-contained offline HTML evidence report")
        command_parser.add_argument("--github-summary", action="store_true", help="append Markdown to GITHUB_STEP_SUMMARY")
        color_group = command_parser.add_mutually_exclusive_group()
        color_group.add_argument("--color", dest="color", action="store_true", help="force ANSI color in text output")
        color_group.add_argument("--no-color", dest="color", action="store_false", help="disable ANSI color in text output")
        command_parser.set_defaults(color=None)

    hidden_legacy = {
        "compare", "compare-http", "compare-http-sequence", "explore-http-sequence",
        "replay-http-sequence", "replay", "export-pack", "replay-pack",
        "export-http-sequence-pack", "replay-http-sequence-pack",
    }
    subparsers._choices_actions = [
        action for action in subparsers._choices_actions
        if getattr(action, "dest", None) not in hidden_legacy
    ]
    # Keep deprecated commands parseable but omit them from generated usage.
    visible = [name for name in subparsers.choices if name not in hidden_legacy]
    subparsers.metavar = "{" + ",".join(visible) + "}"
    return parser


def _write_outputs(args: argparse.Namespace, report: dict[str, object]) -> int:
    if args.output:
        write_json_report(args.output, report)  # type: ignore[arg-type]
    if args.junit:
        write_junit_report(args.junit, report)  # type: ignore[arg-type]
    if getattr(args, "html", None):
        write_html_report(args.html, report)  # type: ignore[arg-type]
    if getattr(args, "github_summary", False):
        write_github_summary(report)  # type: ignore[arg-type]
    if args.format == "json":
        print(report_as_json(report))  # type: ignore[arg-type]
    else:
        print_summary(report, stream=sys.stdout, color=getattr(args, "color", None))  # type: ignore[arg-type]
        if args.output:
            print(f"\nJSON report: {Path(args.output)}")
        if args.junit:
            print(f"JUnit report: {Path(args.junit)}")
        if getattr(args, "html", None):
            print(f"HTML report: {Path(args.html)}")
    if args.subcommand == "demo":
        print("\nThe mismatch is intentional: the second cart read exposes the read-side-effect regression.")
        return 0
    return 1 if report["findings"] else 0  # type: ignore[index]


def _run_replay(args: argparse.Namespace) -> dict[str, object]:
    report_path = Path(args.report)
    # Bound report reads to avoid accidentally loading enormous or malformed artifacts.
    if report_path.stat().st_size > 50 * 1024 * 1024:
        raise ValueError("source report exceeds 50 MiB; use a smaller report artifact")
    source = json.loads(report_path.read_text(encoding="utf-8"))
    findings = source.get("findings") if isinstance(source, dict) else None
    if not isinstance(findings, list) or not findings:
        raise ValueError("source report contains no findings to replay")
    if args.finding < 1 or args.finding > len(findings):
        raise ValueError(f"finding must be between 1 and {len(findings)}")
    finding = findings[args.finding - 1]
    if not isinstance(finding, dict) or not isinstance(finding.get("input"), str):
        raise ValueError("selected finding does not contain a text input")
    input_text = finding["input"]
    if len(input_text.encode("utf-8")) > 10 * 1024 * 1024:
        raise ValueError("selected input exceeds 10 MiB; replay it with a dedicated corpus workflow")

    contract = load_contract(args.contract) if args.contract else None
    replay_report = run_comparison(
        reference=args.reference,
        candidate=args.candidate,
        cases=1,
        strategy="text",
        timeout=args.timeout,
        cwd=args.cwd,
        minimize=False,
        normalize_eol=args.normalize_eol,
        ignore_trailing_whitespace=args.ignore_trailing_whitespace,
        ignore_stderr=args.ignore_stderr,
        ignore_exit_code=args.ignore_exit_code,
        repeat=args.repeat,
        max_output_bytes=args.max_output_bytes,
        input_cases=[input_text],
        input_source="saved-report-replay",
        contract=contract,
    )
    replay_report["replay"] = {
        "source_report": str(report_path),
        "source_finding_number": args.finding,
        "source_input_sha256": finding.get("input_sha256"),
        "note": "Commands were supplied explicitly to this replay invocation; saved commands were not executed.",
    }
    return replay_report


def _run_replay_pack(args: argparse.Namespace) -> dict[str, object]:
    inputs, contract, manifest = load_compatibility_pack(args.pack)
    if args.contract:
        supplied_contract = load_contract(args.contract)
        if supplied_contract.sha256 != contract.sha256:
            raise ValueError(
                "supplied --contract does not match the contract pinned in the pack; "
                "export a new pack to deliberately change the compatibility rules"
            )
    report = run_comparison(
        reference=args.reference,
        candidate=args.candidate,
        cases=len(inputs),
        strategy="text",
        timeout=args.timeout,
        cwd=args.cwd,
        minimize=False,
        normalize_eol=args.normalize_eol,
        ignore_trailing_whitespace=args.ignore_trailing_whitespace,
        ignore_stderr=args.ignore_stderr,
        ignore_exit_code=args.ignore_exit_code,
        repeat=args.repeat,
        max_output_bytes=args.max_output_bytes,
        input_cases=inputs,
        input_source="compatibility-pack-replay",
        contract=contract,
    )
    report["compatibility_pack"] = {
        "path": str(Path(args.pack)),
        "schema_version": manifest["schema_version"],
        "source_report_sha256": manifest.get("source_report_sha256"),
        "contract_sha256": manifest["contract_sha256"],
        "case_count": len(inputs),
        "note": "Commands were supplied explicitly to this replay invocation; saved commands are never executed.",
    }
    return report


def _run_configured(args: argparse.Namespace) -> int:
    config, config_path = load_config(args.config)
    if not config:
        raise ValueError("no twincheck.toml was found; pass --config or create one in the working directory")
    base = config_path.parent if config_path is not None else Path.cwd()

    def local_path(value: str | None) -> str | None:
        if value is None:
            return None
        candidate = Path(value)
        return str(candidate if candidate.is_absolute() else base / candidate)

    contract_path = local_path(config.get("contract", {}).get("file"))
    contract = load_contract(contract_path) if contract_path else None
    explore = config.get("explore", {})
    output = config.get("output", {})
    report: dict[str, object]

    if "targets" in config:
        targets = config["targets"]
        report = run_comparison(
            reference=targets["reference"],
            candidate=targets["candidate"],
            cases=int(explore.get("cases", 100)),
            seed=int(explore.get("seed", 0)),
            strategy=str(explore.get("strategy", "mixed")),
            timeout=float(explore.get("timeout", 5.0)),
            cwd=targets.get("cwd"),
            minimize=bool(explore.get("minimize", False)),
            max_minimize=int(explore.get("max_findings_to_minimize", 1)),
            max_minimization_trials=int(explore.get("max_minimization_trials", 30)),
            repeat=int(explore.get("repeat", 1)),
            contract=contract,
        )
    else:
        http = config["http"]
        reference_url, candidate_url = http["reference_url"], http["candidate_url"]
        headers = parse_request_headers(http.get("headers", []))
        response_headers = http.get("response_headers", [])
        timeout = float(explore.get("timeout", 5.0))
        if http.get("sequence"):
            sequence, sequence_digest = load_sequence(local_path(http["sequence"]))
            reset_sequence = reset_digest = None
            if http.get("reset_sequence"):
                reset_sequence, reset_digest = load_sequence(local_path(http["reset_sequence"]))
            if explore.get("enabled", False):
                if not explore.get("allow_side_effects", False):
                    raise ValueError("[explore].allow_side_effects=true is required for configured stateful exploration")
                if reset_sequence is None:
                    raise ValueError("[http].reset_sequence is required for configured exploration")
                report = run_http_sequence_exploration(
                    reference_url=reference_url,
                    candidate_url=candidate_url,
                    sequence=sequence,
                    sequence_sha256=sequence_digest,
                    reset_sequence=reset_sequence,
                    reset_sequence_sha256=reset_digest,
                    seed=int(explore.get("seed", 0)),
                    max_cases=int(explore.get("cases", 100)),
                    timeout=timeout,
                    repeat=int(explore.get("repeat", 1)),
                    request_headers=headers,
                    response_headers=response_headers,
                    contract=contract,
                    minimize=bool(explore.get("minimize", False)),
                    max_findings_to_minimize=int(explore.get("max_findings_to_minimize", 1)),
                    max_minimization_trials=int(explore.get("max_minimization_trials", 30)),
                    mode=str(explore.get("mode", "static")),
                    max_adaptive_candidates=int(explore.get("max_adaptive_candidates", 20)),
                    max_run_seconds=float(explore.get("max_run_seconds", 60.0)),
                    namespace_header=http.get("namespace_header"),
                    reference_reset_command=http.get("reference_reset_command"),
                    candidate_reset_command=http.get("candidate_reset_command"),
                )
            else:
                report = run_http_sequence_comparison(
                    reference_url=reference_url,
                    candidate_url=candidate_url,
                    sequence=sequence,
                    sequence_sha256=sequence_digest,
                    timeout=timeout,
                    repeat=int(explore.get("repeat", 1)),
                    request_headers=headers,
                    response_headers=response_headers,
                    contract=contract,
                    reset_sequence=reset_sequence,
                    reset_sequence_sha256=reset_digest,
                    namespace_header=http.get("namespace_header"),
                    reference_reset_command=http.get("reference_reset_command"),
                    candidate_reset_command=http.get("candidate_reset_command"),
                )
        elif http.get("schema"):
            schema_doc = load_json_schema(local_path(http["schema"]))
            inputs = generate_schema_inputs(
                schema_doc.schema,
                count=int(explore.get("cases", 100)),
                seed=int(explore.get("seed", 0)),
            )
            report = run_http_comparison(
                reference_url=reference_url,
                candidate_url=candidate_url,
                method=str(http.get("method", "POST")),
                path=str(http.get("path", "/")),
                inputs=inputs,
                seed=int(explore.get("seed", 0)),
                timeout=timeout,
                repeat=int(explore.get("repeat", 1)),
                request_headers=headers,
                response_headers=response_headers,
                contract=contract,
                schema_sha256=schema_doc.sha256,
                schema_title=schema_doc.title,
                requested_cases=int(explore.get("cases", 100)),
            )
        else:
            raise ValueError("[http] must set sequence or schema")
    output_args = argparse.Namespace(
        subcommand="run",
        output=local_path(output.get("json")),
        junit=local_path(output.get("junit")),
        html=local_path(output.get("html")),
        github_summary=bool(output.get("github_summary", False)),
        format=str(output.get("format", "text")),
        color=None,
    )
    return _write_outputs(output_args, report)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    legacy_commands = {
        "compare", "compare-http", "compare-http-sequence", "explore-http-sequence",
        "replay-http-sequence", "replay", "export-pack", "replay-pack",
        "export-http-sequence-pack", "replay-http-sequence-pack",
    }
    original_command = args.subcommand
    if original_command in legacy_commands:
        print(
            f"twincheck: warning: '{original_command}' is a deprecated flat command; "
            "use the noun-verb command form before v1.0",
            file=sys.stderr,
        )
    if original_command == "diff":
        args.subcommand = {"cli": "compare", "http": "compare-http", "sequence": "compare-http-sequence"}[args.diff_command]
    elif original_command == "explore":
        args.subcommand = "explore-http-sequence"
    elif original_command == "pack":
        if args.pack_command == "export":
            args.subcommand = "export-pack" if args.kind == "cli" else "export-http-sequence-pack"
        elif args.pack_command == "replay":
            if args.kind == "cli":
                if not args.reference or not args.candidate:
                    raise SystemExit("pack replay --kind cli requires --reference and --candidate")
                args.subcommand = "replay-pack"
            else:
                if not args.reference_url or not args.candidate_url:
                    raise SystemExit("pack replay --kind http requires --reference-url and --candidate-url")
                args.subcommand = "replay-http-sequence-pack"
        else:
            args.subcommand = "export"
            args.format = args.export_format
    try:
        if args.subcommand == "verify":
            if not args.agent_json:
                raise ValueError("use --agent-json to request the machine-readable verification result")
            raw = sys.stdin.read() if args.report == "-" else Path(args.report).read_text(encoding="utf-8")
            try:
                report_data = json.loads(raw)
            except (json.JSONDecodeError, RecursionError) as exc:
                raise ValueError(f"invalid JSON report: {exc}") from exc
            if not isinstance(report_data, dict) or not isinstance(report_data.get("findings"), list):
                raise ValueError("input must be a TwinCheck JSON report containing a findings array")
            verdict = build_agent_verdict(report_data)
            print(json.dumps(verdict, ensure_ascii=False, separators=(",", ":")))
            return 1 if verdict["verdict"] == "behavioral_difference_found" else 0
        if args.subcommand == "mcp":
            run_mcp_server()
            return 0
        if args.subcommand == "export":
            destination = export_finding(
                args.report, format=args.format, output_path=args.output,
                finding_number=args.finding,
            )
            print(f"Reproducer exported: {destination}")
            return 0
        if args.subcommand == "init":
            result = init_from_openapi(args.openapi, args.output_dir)
            print(json.dumps(result, indent=2))
            print("Review the generated sequence and config before running against local services.")
            return 0
        if args.subcommand == "import":
            if args.import_command == "har":
                result = import_har(
                    args.har_file,
                    args.output,
                    include_prefixes=args.include_prefix,
                    exclude_prefixes=args.exclude_prefix,
                    ignore_static_assets=not args.keep_static_assets,
                    redact_all_query=args.redact_all_query,
                    max_steps=args.max_steps,
                )
                print(json.dumps(result, indent=2))
                print("Review the redacted HAR sequence before replaying it against local test services.")
                return 0
        if args.subcommand == "record":
            result = record_http_session(
                target_url=args.target,
                output_path=args.output,
                listen_host=args.host,
                listen_port=args.port,
                workflow_name=args.name,
                include_prefixes=args.include_prefix,
                exclude_prefixes=args.exclude_prefix,
                ignore_static_assets=not args.keep_static_assets,
                redact_all_query=args.redact_all_query,
                max_steps=args.max_steps,
                upstream_timeout=args.timeout,
                duration=args.duration,
                stop_after=args.stop_after,
            )
            print(json.dumps(result, indent=2))
            print("Review the redacted recorded sequence before replaying it against local test services.")
            return 0
        if args.subcommand == "run":
            return _run_configured(args)
        if args.subcommand == "contract":
            if args.contract_command == "validate":
                contract = load_contract(args.contract_file)
                print(json.dumps({"valid": True, "schema_version": contract.schema_version,
                                  "name": contract.name, "sha256": contract.sha256}, indent=2))
                return 0
            if args.runs < 2 or args.runs > 100:
                raise ValueError("--runs must be between 2 and 100")
            if args.timeout <= 0:
                raise ValueError("--timeout must be greater than zero")
            if args.input_file and args.input is not None:
                raise ValueError("choose either --input or --input-file, not both")
            if args.input_file:
                input_path = Path(args.input_file)
                if input_path.stat().st_size > 1_000_000:
                    raise ValueError("inference input exceeds 1 MiB")
                input_text = input_path.read_text(encoding="utf-8")
            else:
                input_text = args.input if args.input is not None else sys.stdin.read()
            command = parse_command(args.reference)
            observations = []
            for run_index in range(args.runs):
                result = run_program(command, input_text, timeout=args.timeout, max_output_bytes=1_000_000)
                if result.timed_out or result.returncode != 0:
                    raise ValueError(f"reference execution {run_index + 1} failed or timed out; no contract was written")
                if result.stdout_truncated or result.output_limit_exceeded:
                    raise ValueError(f"reference execution {run_index + 1} exceeded the output limit")
                try:
                    value = json.loads(result.stdout)
                except (json.JSONDecodeError, RecursionError) as exc:
                    raise ValueError(f"reference execution {run_index + 1} did not produce valid JSON") from exc
                if not isinstance(value, dict):
                    raise ValueError("reference command must emit one JSON object per execution")
                observations.append(value)
            contract, samples = infer_contract_from_samples(observations, name=args.name)
            contract_path = Path(args.output)
            contract_path.parent.mkdir(parents=True, exist_ok=True)
            contract_path.write_text(json.dumps(contract.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            samples_path = Path(args.samples_output)
            samples_path.parent.mkdir(parents=True, exist_ok=True)
            samples_path.write_text(json.dumps(samples, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"Inferred contract: {contract_path}")
            print(f"Sample evidence:   {samples_path}")
            print(f"Variable fields:   {len(contract.stdout.ignore_paths) + len(contract.stdout.value_rules)}")
            print(f"Contract SHA-256:  {contract.sha256}")
            print("Review inferred rules and samples before using this contract for compatibility decisions.")
            return 0
        if args.subcommand == "demo":
            report = run_demo(seed=args.seed)
            if not report.get("findings"):
                raise RuntimeError("the demo did not detect its intentionally seeded regression")
            return _write_outputs(args, report)
        if args.subcommand == "export-pack":
            manifest = export_cases_from_report(args.report, args.output)
            print(f"Exported {manifest['case_count']} unique counterexample(s) to {Path(args.output)}")
            print(f"Pinned contract SHA-256: {manifest['contract_sha256']}")
            return 0
        if args.subcommand == "export-http-sequence-pack":
            manifest = export_stateful_sequence_pack(args.report, args.output, finding_number=args.finding)
            print(f"Exported stateful HTTP finding {manifest['source_finding_number']} to {Path(args.output)}")
            print(f"Sequence SHA-256: {manifest['sequence_file_sha256']}")
            print(f"Pinned contract SHA-256: {manifest['contract_sha256']}")
            return 0
        if args.subcommand == "replay-http-sequence-pack":
            if not args.allow_side_effects:
                raise ValueError("stateful HTTP regression-pack replay requires --allow-side-effects; saved steps may modify local service data")
            sequence, sequence_digest, reset_sequence, reset_digest, contract, manifest = load_stateful_sequence_pack(args.pack)
            report = run_http_sequence_comparison(
                reference_url=args.reference_url, candidate_url=args.candidate_url, sequence=sequence,
                sequence_sha256=sequence_digest, timeout=args.timeout, repeat=args.repeat,
                max_output_bytes=args.max_output_bytes, request_headers=parse_request_headers(args.header),
                response_headers=args.response_header, contract=contract, reset_sequence=reset_sequence,
                reset_sequence_sha256=reset_digest,
                namespace_header=args.namespace_header,
                reference_reset_command=args.reference_reset_command,
                candidate_reset_command=args.candidate_reset_command,
            )
            report["stateful_regression_pack"] = {
                "path": str(Path(args.pack)), "schema_version": manifest["schema_version"],
                "source_report_sha256": manifest["source_report_sha256"],
                "source_finding_number": manifest["source_finding_number"],
                "sequence_file_sha256": manifest["sequence_file_sha256"],
                "contract_sha256": manifest["contract_sha256"], "reset_enabled": manifest["reset_enabled"],
            }
            report["replay"] = {"side_effects_acknowledged": True, "request_header_values_recorded": False,
                                "source_sequence_sha256": manifest["sequence_source_sha256"]}
            return _write_outputs(args, report)
        if args.subcommand == "replay-pack":
            report = _run_replay_pack(args)
        elif args.subcommand == "replay":
            report = _run_replay(args)
        elif args.subcommand == "replay-http-sequence":
            if not args.allow_side_effects:
                raise ValueError("stateful HTTP replay requires --allow-side-effects; saved steps may modify local service data")
            report_path = Path(args.report)
            if report_path.stat().st_size > 50 * 1024 * 1024:
                raise ValueError("source report exceeds 50 MiB")
            source_report = json.loads(report_path.read_text(encoding="utf-8"))
            if not isinstance(source_report, dict) or source_report.get("input_source") not in {
                "stateful-http-sequence", "stateful-http-exploration"
            }:
                raise ValueError("source report is not a TwinCheck stateful HTTP sequence or exploration report")
            source_findings = source_report.get("findings")
            if not isinstance(source_findings, list) or not source_findings:
                raise ValueError("source report contains no stateful sequence findings to replay")
            if args.finding < 1 or args.finding > len(source_findings):
                raise ValueError(f"finding must be between 1 and {len(source_findings)}")
            selected_finding = source_findings[args.finding - 1]
            if not isinstance(selected_finding, dict):
                raise ValueError("selected finding is malformed")
            sequence = selected_finding.get("sequence_definition")
            validate_sequence(sequence)
            digest = selected_finding.get("sequence_file_sha256")
            if not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
                raise ValueError("selected finding does not contain a valid source sequence hash")
            canonical_sequence = json.dumps(sequence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            canonical_digest = hashlib.sha256(canonical_sequence.encode("utf-8")).hexdigest()
            if selected_finding.get("sequence_canonical_sha256") != canonical_digest:
                raise ValueError("saved stateful sequence does not match its canonical SHA-256; report may have been modified")
            saved_contract = source_report.get("compatibility_contract")
            if not isinstance(saved_contract, dict):
                raise ValueError("source report does not contain a compatibility contract")
            contract = contract_from_dict(saved_contract)
            if source_report.get("compatibility_contract_sha256") != contract.sha256:
                raise ValueError("saved compatibility contract hash does not match the report")
            saved_reset = source_report.get("state_reset", {})
            if not isinstance(saved_reset, dict):
                raise ValueError("source report state_reset metadata is malformed")
            reset_sequence = None
            reset_sequence_digest = None
            if saved_reset.get("enabled"):
                embedded_reset = saved_reset.get("sequence_definition")
                validate_sequence(embedded_reset)
                canonical_reset = json.dumps(embedded_reset, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                canonical_reset_digest = hashlib.sha256(canonical_reset.encode("utf-8")).hexdigest()
                if saved_reset.get("canonical_sha256") != canonical_reset_digest:
                    raise ValueError("saved reset sequence canonical SHA-256 does not match; report may have been modified")
                reset_sequence = embedded_reset
                reset_sequence_digest = saved_reset.get("sequence_sha256")
                if not isinstance(reset_sequence_digest, str) or len(reset_sequence_digest) != 64 or any(char not in "0123456789abcdef" for char in reset_sequence_digest):
                    raise ValueError("saved reset sequence does not contain a valid source SHA-256")
            if args.reset_sequence:
                supplied_reset, supplied_reset_digest = load_sequence(args.reset_sequence)
                supplied_canonical = json.dumps(supplied_reset, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                if reset_sequence is not None and hashlib.sha256(supplied_canonical.encode("utf-8")).hexdigest() != saved_reset.get("canonical_sha256"):
                    raise ValueError("supplied --reset-sequence differs from the reset workflow pinned in the report")
                reset_sequence, reset_sequence_digest = supplied_reset, supplied_reset_digest
            report = run_http_sequence_comparison(
                reference_url=args.reference_url,
                candidate_url=args.candidate_url,
                sequence=sequence,
                sequence_sha256=digest,
                timeout=args.timeout,
                repeat=args.repeat,
                max_output_bytes=args.max_output_bytes,
                request_headers=parse_request_headers(args.header),
                response_headers=args.response_header,
                contract=contract,
                reset_sequence=reset_sequence,
                reset_sequence_sha256=reset_sequence_digest,
                namespace_header=args.namespace_header,
                reference_reset_command=args.reference_reset_command,
                candidate_reset_command=args.candidate_reset_command,
            )
            report["replay"] = {
                "source_report_path": str(report_path),
                "source_finding_number": args.finding,
                "source_sequence_sha256": digest,
                "side_effects_acknowledged": True,
                "reset_sequence_sha256": reset_sequence_digest,
                "request_header_values_recorded": False,
            }
        elif args.subcommand == "explore-http-sequence":
            if not args.allow_side_effects:
                raise ValueError("stateful HTTP exploration requires --allow-side-effects; generated sequences may modify local service data")
            sequence, sequence_digest = load_sequence(args.sequence)
            reset_sequence, reset_sequence_digest = load_sequence(args.reset_sequence)
            headers = parse_request_headers(args.header)
            report = run_http_sequence_exploration(
                reference_url=args.reference_url,
                candidate_url=args.candidate_url,
                sequence=sequence,
                sequence_sha256=sequence_digest,
                reset_sequence=reset_sequence,
                reset_sequence_sha256=reset_sequence_digest,
                seed=args.seed,
                max_cases=args.cases,
                timeout=args.timeout,
                repeat=args.repeat,
                max_output_bytes=args.max_output_bytes,
                request_headers=headers,
                response_headers=args.response_header,
                contract=load_contract(args.contract) if args.contract else None,
                minimize=args.minimize,
                max_findings_to_minimize=args.max_findings_to_minimize,
                max_minimization_trials=args.max_minimization_trials,
                mode=args.mode,
                max_adaptive_candidates=args.max_adaptive_candidates,
                max_run_seconds=args.max_run_seconds,
                namespace_header=args.namespace_header,
                reference_reset_command=args.reference_reset_command,
                candidate_reset_command=args.candidate_reset_command,
            )
        elif args.subcommand == "compare-http-sequence":
            sequence, sequence_digest = load_sequence(args.sequence)
            if args.reset_sequence:
                reset_sequence, reset_sequence_digest = load_sequence(args.reset_sequence)
            else:
                reset_sequence, reset_sequence_digest = None, None
            headers = parse_request_headers(args.header)
            report = run_http_sequence_comparison(
                reference_url=args.reference_url,
                candidate_url=args.candidate_url,
                sequence=sequence,
                sequence_sha256=sequence_digest,
                timeout=args.timeout,
                repeat=args.repeat,
                max_output_bytes=args.max_output_bytes,
                request_headers=headers,
                response_headers=args.response_header,
                contract=load_contract(args.contract) if args.contract else None,
                reset_sequence=reset_sequence,
                reset_sequence_sha256=reset_sequence_digest,
                namespace_header=args.namespace_header,
                reference_reset_command=args.reference_reset_command,
                candidate_reset_command=args.candidate_reset_command,
            )
        elif args.subcommand == "compare-http":
            schema_doc = load_json_schema(args.schema)
            inputs = generate_schema_inputs(schema_doc.schema, count=args.cases, seed=args.seed)
            headers = parse_request_headers(args.header)
            report = run_http_comparison(
                reference_url=args.reference_url,
                candidate_url=args.candidate_url,
                method=args.method,
                path=args.path,
                inputs=inputs,
                seed=args.seed,
                timeout=args.timeout,
                repeat=args.repeat,
                max_output_bytes=args.max_output_bytes,
                request_headers=headers,
                response_headers=args.response_header,
                contract=load_contract(args.contract) if args.contract else None,
                schema_sha256=schema_doc.sha256,
                schema_title=schema_doc.title,
                requested_cases=args.cases,
            )
        else:
            schema_inputs = None
            input_source = None
            input_metadata = None
            strategy = args.strategy
            if args.schema:
                if args.corpus:
                    raise ValueError("--schema and --corpus cannot be combined in this release; choose schema-guided generation or a saved corpus")
                schema_doc = load_json_schema(args.schema)
                schema_inputs = generate_schema_inputs(schema_doc.schema, count=args.cases, seed=args.seed)
                input_source = "json-schema"
                strategy = "json-schema"
                input_metadata = {
                    "method": "json-schema",
                    "json_schema_sha256": schema_doc.sha256,
                    "schema_title": schema_doc.title,
                    "unique_sample_count": len(schema_inputs),
                    "seed": args.seed,
                }
            report = run_comparison(
                reference=args.reference,
                candidate=args.candidate,
                cases=args.cases,
                seed=args.seed,
                strategy=strategy,
                timeout=args.timeout,
                cwd=args.cwd,
                corpus=args.corpus,
                minimize=args.minimize,
                max_minimize=args.max_minimize,
                max_minimization_trials=args.max_minimization_trials,
                normalize_eol=args.normalize_eol,
                ignore_trailing_whitespace=args.ignore_trailing_whitespace,
                ignore_stderr=args.ignore_stderr,
                ignore_exit_code=args.ignore_exit_code,
                repeat=args.repeat,
                max_output_bytes=args.max_output_bytes,
                input_cases=schema_inputs,
                input_source=input_source,
                input_metadata=input_metadata,
                contract=load_contract(args.contract) if args.contract else None,
            )
        return _write_outputs(args, report)
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"twincheck: error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("twincheck: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
