# Configuration

TwinCheck can load a local twincheck.toml automatically when you run twincheck run, or use an explicit file with --config.

## CLI targets

~~~toml
[targets]
reference = "python reference.py"
candidate = "python candidate.py"
cwd = "."

[explore]
cases = 100
seed = 17
strategy = "mixed"
timeout = 5.0
repeat = 1

[contract]
file = "compatibility-contract.json"

[output]
json = "reports/result.json"
junit = "reports/result.xml"
html = "reports/result.html"
format = "text"
github_summary = false
~~~

## Stateful HTTP targets

~~~toml
[http]
reference_url = "http://127.0.0.1:8001"
candidate_url = "http://127.0.0.1:8002"
sequence = "workflow.json"
reset_sequence = "reset.json"
headers = []
response_headers = ["etag"]

[explore]
enabled = false
allow_side_effects = false
cases = 40
seed = 17
timeout = 5.0
repeat = 1
mode = "static"

[contract]
file = "compatibility-contract.json"

[output]
json = "reports/http.json"
html = "reports/http.html"
format = "text"
~~~

Set both targets or both HTTP URLs. A stateful sequence exploration requires a reset sequence and explicit allow_side_effects = true; it sends repeated state-changing requests to local services. TwinCheck's HTTP adapter only permits loopback origins.

## Generate a starting configuration

- twincheck init --openapi openapi.json creates endpoint metadata, request schemas, a starter sequence, a v2 contract, and a twincheck.toml file.
- twincheck import har traffic.har --output har-sequence.json creates a redacted stateful sequence draft.

Generated sequences are starting points, not verified workflows. Review path captures, dependencies, request bodies, and reset semantics before replaying them.
