import json
import tempfile
import unittest
from pathlib import Path

from twincheck.compare import CompareOptions, difference_kinds
from twincheck.contract import CompatibilityContract, contract_from_dict, load_contract
from twincheck.runner import Observation


class ContractTests(unittest.TestCase):
    def observation(self, *, stdout="", stderr="", returncode=0, timed_out=False):
        return Observation(returncode, stdout, stderr, timed_out, 0.001)

    def test_json_contract_ignores_volatile_fields_and_object_key_order(self):
        contract = contract_from_dict({
            "schema_version": 1,
            "name": "api-response",
            "stdout": {"mode": "json", "ignore_paths": ["/request_id", "/meta/generated_at"]},
        })
        reference = self.observation(stdout='{"ok":true,"request_id":"ref","meta":{"generated_at":"yesterday"},"data":{"n":1}}\n')
        candidate = self.observation(stdout='{"data":{"n":1},"meta":{"generated_at":"today"},"request_id":"candidate","ok":true}\n')
        self.assertEqual(difference_kinds(reference, candidate, CompareOptions(contract=contract)), [])

    def test_nested_json_pointer_escaping_and_array_redaction(self):
        contract = contract_from_dict({
            "stdout": {"mode": "json", "ignore_paths": ["/a~1b/~0key", "/items/1"]}
        })
        reference = self.observation(stdout='{"a/b":{"~key":"x","keep":1},"items":["first","volatile-a","last"]}')
        candidate = self.observation(stdout='{"items":["first","volatile-b","last"],"a/b":{"~key":"changed","keep":1}}')
        self.assertEqual(difference_kinds(reference, candidate, CompareOptions(contract=contract)), [])

    def test_json_contract_compares_numbers_by_numeric_value(self):
        contract = contract_from_dict({"stdout": {"mode": "json"}})
        reference = self.observation(stdout='{"value":1}')
        candidate = self.observation(stdout='{"value":1.0}')
        self.assertEqual(difference_kinds(reference, candidate, CompareOptions(contract=contract)), [])

    def test_json_contract_rejects_invalid_json_even_if_both_outputs_match(self):
        contract = contract_from_dict({"stdout": {"mode": "json"}})
        observation = self.observation(stdout="not-json")
        self.assertEqual(
            difference_kinds(observation, observation, CompareOptions(contract=contract)),
            ["stdout_invalid_json"],
        )

    def test_contract_can_exclude_exit_code_and_timeout(self):
        contract = contract_from_dict({"compare_exit_code": False, "compare_timeout": False})
        reference = self.observation(returncode=0, timed_out=False)
        candidate = self.observation(returncode=None, timed_out=True)
        self.assertEqual(difference_kinds(reference, candidate, CompareOptions(contract=contract)), [])

    def test_contract_hash_is_stable_and_sensitive_to_policy(self):
        first = contract_from_dict({"name": "same", "stdout": {"mode": "json"}})
        second = contract_from_dict({"stdout": {"mode": "json"}, "name": "same"})
        third = contract_from_dict({"name": "same", "stdout": {"mode": "exact"}})
        self.assertEqual(first.sha256, second.sha256)
        self.assertNotEqual(first.sha256, third.sha256)
        self.assertEqual(len(first.sha256), 64)

    def test_contract_validation_is_strict(self):
        with self.assertRaises(ValueError):
            contract_from_dict({"unknown": True})
        with self.assertRaises(ValueError):
            contract_from_dict({"stdout": {"mode": "json", "ignore_paths": ["not-a-pointer"]}})
        with self.assertRaises(ValueError):
            contract_from_dict({"stdout": {"mode": "exact", "ignore_paths": ["/field"]}})
        with self.assertRaises(ValueError):
            contract_from_dict({"stdout": {"mode": "json", "ignore_paths": ["/bad~escape"]}})
        with self.assertRaises(ValueError):
            contract_from_dict({"schema_version": True})

    def test_load_contract_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "contract.json"
            path.write_text(json.dumps({"name": "from-file", "stdout": {"mode": "json"}}), encoding="utf-8")
            contract = load_contract(path)
            self.assertEqual(contract.name, "from-file")
            self.assertEqual(contract.stdout.mode, "json")

    def test_load_contract_rejects_oversized_file_at_the_read_boundary(self):
        from twincheck.contract import _MAX_CONTRACT_BYTES

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "oversized.json"
            path.write_bytes(b" " * (_MAX_CONTRACT_BYTES + 1))
            with self.assertRaisesRegex(ValueError, "exceeds 1 MiB"):
                load_contract(path)


    def test_v2_wildcard_ignore_paths_apply_to_each_array_item(self):
        contract = contract_from_dict({
            "schema_version": 2,
            "stdout": {"mode": "json", "ignore_paths": ["/items/*/request_id"]},
        })
        left = self.observation(stdout='{"items":[{"request_id":"a","value":1},{"request_id":"b","value":2}]}')
        right = self.observation(stdout='{"items":[{"request_id":"x","value":1},{"request_id":"y","value":2}]}')
        self.assertEqual(difference_kinds(left, right, CompareOptions(contract=contract)), [])

    def test_v2_unordered_arrays_are_multisets(self):
        contract = contract_from_dict({
            "schema_version": 2,
            "stdout": {"mode": "json", "unordered_arrays": ["/items"]},
        })
        left = self.observation(stdout='{"items":[{"id":1},{"id":2},{"id":2}]}')
        reordered = self.observation(stdout='{"items":[{"id":2},{"id":1},{"id":2}]}')
        missing_duplicate = self.observation(stdout='{"items":[{"id":2},{"id":1},{"id":3}]}')
        self.assertEqual(difference_kinds(left, reordered, CompareOptions(contract=contract)), [])
        self.assertEqual(difference_kinds(left, missing_duplicate, CompareOptions(contract=contract)), ["stdout"])

    def test_v2_sorted_arrays_by_key(self):
        contract = contract_from_dict({
            "schema_version": 2,
            "stdout": {"mode": "json", "sort_arrays_by": {"/items": "id"}},
        })
        left = self.observation(stdout='{"items":[{"id":"b","v":2},{"id":"a","v":1}]}')
        right = self.observation(stdout='{"items":[{"id":"a","v":1},{"id":"b","v":2}]}')
        self.assertEqual(difference_kinds(left, right, CompareOptions(contract=contract)), [])

    def test_v2_numeric_tolerances_and_value_rules(self):
        contract = contract_from_dict({
            "schema_version": 2,
            "stdout": {
                "mode": "json",
                "numeric_tolerances": {"/temperature": {"absolute": 0.1, "relative": 0.01}},
                "value_rules": {
                    "/id": {"type": "uuid"},
                    "/created": {"type": "iso8601"},
                    "/count": {"type": "integer"},
                    "/label": {"type": "non_empty_string"},
                    "/code": {"type": "regex", "pattern": "ORD-[0-9]{4}"},
                },
            },
        })
        left = self.observation(stdout='{"temperature":20.0,"id":"00000000-0000-4000-8000-000000000001","created":"2026-01-01T00:00:00Z","count":4,"label":"ready","code":"ORD-1234"}')
        right = self.observation(stdout='{"temperature":20.05,"id":"00000000-0000-4000-8000-000000000002","created":"2026-01-02T00:00:00Z","count":4.0,"label":"done","code":"ORD-9999"}')
        self.assertEqual(difference_kinds(left, right, CompareOptions(contract=contract)), [])
        invalid = self.observation(stdout='{"temperature":20.05,"id":"not-a-uuid","created":"2026-01-02T00:00:00Z","count":4,"label":"done","code":"ORD-9999"}')
        self.assertEqual(difference_kinds(left, invalid, CompareOptions(contract=contract)), ["stdout"])

    def test_v2_latency_budgets_compare_candidate_observation(self):
        contract = contract_from_dict({"schema_version": 2, "max_latency_ratio": 2.0, "max_latency_ms": 100})
        reference = Observation(0, "ok", "", False, 0.02)
        within = Observation(0, "ok", "", False, 0.04)
        over_ratio = Observation(0, "ok", "", False, 0.05)
        over_absolute = Observation(0, "ok", "", False, 0.2)
        options = CompareOptions(contract=contract)
        self.assertEqual(difference_kinds(reference, within, options), [])
        self.assertEqual(difference_kinds(reference, over_ratio, options), ["latency_budget"])
        self.assertEqual(difference_kinds(reference, over_absolute, options), ["latency_budget"])

    def test_v1_contracts_remain_backward_compatible(self):
        legacy = contract_from_dict({
            "schema_version": 1, "name": "legacy",
            "stdout": {"mode": "json", "ignore_paths": ["/nonce"]},
        })
        self.assertEqual(legacy.schema_version, 1)
        self.assertEqual(legacy.to_dict()["schema_version"], 1)
        self.assertNotIn("unordered_arrays", legacy.to_dict()["stdout"])


if __name__ == "__main__":
    unittest.main()
