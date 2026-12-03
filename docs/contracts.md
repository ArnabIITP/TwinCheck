# Compatibility contracts

TwinCheck accepts both the original v1 contract format and the backward-compatible v2 format.

- [Contract v1 JSON Schema](compatibility-contract-v1.schema.json)
- [Contract v2 JSON Schema](compatibility-contract-v2.schema.json)

## V1

V1 supports exact text or JSON comparison, selected JSON Pointer ignore paths, exit-code comparison, and timeout comparison. Existing v1 documents remain valid and retain v1 serialization when loaded and re-saved.

## V2

V2 adds wildcard JSON Pointer segments, multiset comparison for unordered arrays, deterministic sorting of arrays by object key, absolute and relative numeric tolerances, typed JSON value rules, and optional maximum candidate latency budgets.

Supported typed value rules are UUID, ISO-8601 date/time, integer, non-empty string, and a bounded regular-expression rule.

V2 rules are declarative. Contract files never execute code. Review inferred or hand-authored relaxation rules before trusting a comparison: ignoring too much can hide a real incompatibility.
