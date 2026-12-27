# CLI reference

The preferred command structure groups actions by noun and verb.

## Compare

~~~bash
twincheck diff cli --reference "python old.py" --candidate "python new.py" --cases 100
twincheck diff http --reference-url http://127.0.0.1:8001 --candidate-url http://127.0.0.1:8002 --schema request.schema.json
twincheck diff sequence --reference-url http://127.0.0.1:8001 --candidate-url http://127.0.0.1:8002 --sequence workflow.json
~~~

## Explore

~~~bash
twincheck explore --reference-url http://127.0.0.1:8001 --candidate-url http://127.0.0.1:8002 --sequence workflow.json --reset-sequence reset.json --allow-side-effects
~~~

## Contracts and imports

~~~bash
twincheck contract infer --reference "python service.py" --runs 3
twincheck contract validate compatibility-contract.json
twincheck init --openapi openapi.json
twincheck import har traffic.har --include-prefix /api/
twincheck record --target http://127.0.0.1:8000 --port 8080 --output workflow.json
twincheck run
~~~

## Packs and agent verification

~~~bash
twincheck pack export --report reports/result.json --output regression-pack/
twincheck pack replay --pack regression-pack/ --reference "python old.py" --candidate "python new.py"
twincheck pack to-pytest reports/result.json --output tests/test_regression.py
twincheck verify reports/result.json --agent-json
~~~

Old flat command names remain parseable as hidden, deprecated aliases through the pre-1.0 period. The CLI prints a deprecation warning when they are used.
