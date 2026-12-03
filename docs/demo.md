# Coding-agent verification demo

TwinCheck can independently verify a refactor or replacement proposed by a coding agent.

## Run the deterministic demonstration

~~~bash
python -m pip install -e .
twincheck demo --output reports/demo.json --html reports/demo.html
twincheck verify reports/demo.json --agent-json
~~~

The demo launches two small HTTP services in-process on ephemeral loopback ports. The reference behaves normally. The candidate intentionally mutates its cart when the cart is read. TwinCheck runs the same stateful shopping-cart sequence on both services, catches the divergence on the repeated read, and saves JSON and offline HTML evidence.

## Export a standalone regression

~~~bash
twincheck export --format pytest reports/demo.json --output tests/test_cart_regression.py
twincheck export --format markdown reports/demo.json --output reports/cart-regression.md
~~~

A generated reproducer is an observation of the selected case. Review it before running it, and do not use secrets or production data.

## Live report and terminal recording

The documentation deployment generates a fresh HTML report from the same demo command. For a local terminal recording, install VHS and run:

~~~bash
vhs docs/demo.tape
~~~

The recording is a reproducible shell walkthrough; it is not a benchmark or a proof of general compatibility.
