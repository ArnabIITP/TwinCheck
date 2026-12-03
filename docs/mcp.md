# TwinCheck MCP server

TwinCheck offers an optional local MCP server for coding agents.

Install and start it:

~~~bash
python -m pip install "twincheck[mcp]"
twincheck mcp
~~~

The server uses stdio and exposes four tools: compare_cli, compare_http, explore_sequence, and replay_pack.

## Safety boundaries

- CLI targets execute with the permissions of the account running the MCP server. Only configure trusted commands and synthetic data.
- HTTP comparisons and stateful exploration are limited by TwinCheck's loopback URL validator. They are not a sandbox.
- HTTP comparisons, stateful exploration and HTTP pack replay require explicit side-effect acknowledgement.
- Review imported HAR/OpenAPI sequences and regression packs before replay. Do not provide secrets or customer data.

A clean result means only that no difference was observed in the cases executed. The MCP server does not claim general equivalence or business correctness.
