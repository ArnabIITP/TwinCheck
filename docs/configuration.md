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
namespace_header = "X-TwinCheck-Run-Id"
reference_reset_command = "python reset_reference.py"
candidate_reset_command = "python reset_candidate.py"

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

The optional namespace_header adds a unique run identifier to each comparison; the same value is sent to both targets for one repeat, and a new value is generated for the next repeat. Separate comparison invocations receive different identifiers, which helps avoid collisions in parallel test runs. This helps applications isolate per-test records without putting the header value in evidence reports.

The optional reference_reset_command and candidate_reset_command hooks run before each repeat for their respective targets. They are parsed into argv without a shell, run with the configured timeout, and their stdout/stderr are not copied into reports. Use trusted, local reset scripts only.

## Generate a starting configuration

- twincheck init --openapi openapi.json creates endpoint metadata, request schemas, a starter sequence, a v2 contract, and a twincheck.toml file.
- twincheck import har traffic.har --output har-sequence.json creates a redacted stateful sequence draft.

Generated sequences are starting points, not verified workflows. Review path captures, dependencies, request bodies, and reset semantics before replaying them.
