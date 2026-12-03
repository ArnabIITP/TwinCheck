# TwinCheck

**Black-box differential testing for command-line programs and stateful HTTP APIs.**

TwinCheck runs a reference implementation and a candidate replacement against the same inputs, compares observable behavior, and turns differences into minimized, replayable evidence.

<div class="grid cards" markdown>

-   :material-rocket-launch:{ .lg .middle } **Get started**

    ---

    Install TwinCheck and run the self-contained regression demo.

    [Quick start](quickstart.md)

-   :material-api:{ .lg .middle } **Stateful HTTP**

    ---

    Compare multi-step workflows with captured values, cookies, reset checks, and bounded exploration.

    [Stateful HTTP guide](stateful-regression-pack-v1.md)

-   :material-file-code:{ .lg .middle } **Python API**

    ---

    Use command, HTTP, sequence, inference, replay, and report functions from Python.

    [Python API](python-api.md)

-   :material-robot:{ .lg .middle } **Coding-agent integration**

    ---

    Get compact JSON verdicts or expose local verification tools over MCP.

    [MCP server](mcp.md)

</div>

## How it works

![TwinCheck differential-testing flow](assets/architecture.svg)

![25-second TwinCheck demo](assets/twincheck-demo.gif)

1. Provide trusted reference and candidate targets.
2. Run the same deterministic inputs or stateful request sequence against each.
3. Compare outputs, exit codes, status codes, selected headers, timing, and captured state transitions.
4. Minimize stable divergences and export pytest, curl, Markdown, or regression-pack evidence.
5. Feed the result into CI or a coding agent.

## See the stateful demo

The [live-generated HTML report](demo-report.html) is built from the actual twincheck demo command during documentation deployment. The demo starts two isolated loopback services on ephemeral ports, intentionally introduces a read-side-effect bug in the candidate, and shows where the second read diverges.

## Safety and limits

TwinCheck is not a sandbox. CLI targets execute with the current user's permissions, and stateful HTTP requests can mutate local services. Use trusted programs and synthetic data. A clean result applies only to the cases and workflows executed; it is not proof of general equivalence or business correctness.

## Project status

TwinCheck is pre-1.0. See the [changelog](https://github.com/ArnabIITP/TwinCheck/blob/main/CHANGELOG.md) and [release process](release-process.md) for the version and compatibility policy.
