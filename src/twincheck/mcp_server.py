"""Optional MCP server exposing TwinCheck's loopback-safe APIs."""
from __future__ import annotations
from typing import Any

from .api import (
    compare_commands as compare_commands_api,
    compare_http as compare_http_api,
    explore_sequence as explore_sequence_api,
    replay_pack as replay_pack_api,
)
from .contract import contract_from_dict


def create_mcp_server():
    """Create the optional FastMCP server only when the extra is installed."""
    try:
        from fastmcp import FastMCP
    except ImportError as exc:
        raise RuntimeError(
            'MCP support requires the optional extra: pip install "twincheck[mcp]"'
        ) from exc

    server = FastMCP("TwinCheck")

    @server.tool
    def compare_cli(
        reference: str,
        candidate: str,
        cases: int = 100,
        seed: int = 0,
        strategy: str = "mixed",
        timeout: float = 5.0,
        contract: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Differentially test two trusted local CLI commands."""
        parsed = contract_from_dict(contract) if contract is not None else None
        return compare_commands_api(
            reference, candidate, cases=cases, seed=seed, strategy=strategy,
            timeout=timeout, contract=parsed,
        )

    @server.tool
    def compare_http(
        reference_url: str,
        candidate_url: str,
        method: str,
        path: str,
        inputs: list[Any],
        timeout: float = 5.0,
        contract: dict[str, Any] | None = None,
        allow_side_effects: bool = False,
    ) -> dict[str, Any]:
        """Compare JSON requests against two loopback HTTP implementations."""
        if allow_side_effects is not True:
            raise ValueError("set allow_side_effects=true to acknowledge HTTP request side effects")
        parsed = contract_from_dict(contract) if contract is not None else None
        return compare_http_api(
            reference_url, candidate_url, method=method, path=path,
            inputs=inputs, timeout=timeout, contract=parsed,
        )

    @server.tool
    def explore_sequence(
        reference_url: str,
        candidate_url: str,
        sequence: dict[str, Any],
        reset_sequence: dict[str, Any],
        allow_side_effects: bool = False,
        seed: int = 0,
        max_cases: int = 40,
        timeout: float = 5.0,
        mode: str = "static",
        namespace_header: str | None = None,
        reference_reset_command: str | None = None,
        candidate_reset_command: str | None = None,
    ) -> dict[str, Any]:
        """Explore resettable loopback workflows after explicit side-effect acknowledgement."""
        if allow_side_effects is not True:
            raise ValueError(
                "set allow_side_effects=true to acknowledge that sequence requests may mutate local service state"
            )
        return explore_sequence_api(
            reference_url, candidate_url, sequence, reset_sequence,
            seed=seed, max_cases=max_cases, timeout=timeout, mode=mode,
            namespace_header=namespace_header,
            reference_reset_command=reference_reset_command,
            candidate_reset_command=candidate_reset_command,
        )

    @server.tool
    def replay_pack(
        pack_dir: str,
        reference: str | None = None,
        candidate: str | None = None,
        reference_url: str | None = None,
        candidate_url: str | None = None,
        timeout: float = 5.0,
        repeat: int = 1,
        allow_side_effects: bool = False,
        namespace_header: str | None = None,
        reference_reset_command: str | None = None,
        candidate_reset_command: str | None = None,
    ) -> dict[str, Any]:
        """Replay a reviewed TwinCheck regression pack."""
        if reference_url is not None or candidate_url is not None:
            if allow_side_effects is not True:
                raise ValueError("set allow_side_effects=true to acknowledge stateful pack replay side effects")
        return replay_pack_api(
            pack_dir, reference=reference, candidate=candidate,
            reference_url=reference_url, candidate_url=candidate_url,
            timeout=timeout, repeat=repeat,
            namespace_header=namespace_header,
            reference_reset_command=reference_reset_command,
            candidate_reset_command=candidate_reset_command,
        )

    return server


def run_mcp_server() -> None:
    """Run the optional MCP server over stdio for a local coding-agent client."""
    create_mcp_server().run(transport="stdio")
