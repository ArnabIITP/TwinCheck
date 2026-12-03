from __future__ import annotations
import unittest
from twincheck.inference import infer_contract_from_samples


class ContractInferenceTests(unittest.TestCase):
    def test_variable_uuid_and_timestamp_become_typed_rules(self):
        first = {"id": "00000000-0000-4000-8000-000000000001",
                 "created": "2026-12-03T10:00:00Z", "status": "ready"}
        second = {"id": "00000000-0000-4000-8000-000000000002",
                  "created": "2026-12-03T10:00:01Z", "status": "ready"}
        contract, samples = infer_contract_from_samples([first, second])
        self.assertEqual(contract.stdout.value_rules, (
            ("/created", contract.stdout.value_rules[0][1]),
            ("/id", contract.stdout.value_rules[1][1]),
        ))
        rules = dict(contract.stdout.value_rules)
        self.assertEqual(rules["/id"].type, "uuid")
        self.assertEqual(rules["/created"].type, "iso8601")
        self.assertEqual(contract.stdout.ignore_paths, ())
        self.assertEqual(samples["observation_count"], 2)

    def test_unrecognized_varying_fields_are_ignored_and_samples_retained(self):
        contract, samples = infer_contract_from_samples([
            {"body": {"token": "alpha"}, "headers": {"x-trace": "one"}},
            {"body": {"token": "beta"}, "headers": {"x-trace": "two"}},
        ])
        self.assertEqual(contract.stdout.ignore_paths, ("/body/token", "/headers/x-trace"))
        self.assertEqual(samples["inferred_samples"]["/body/token"], ["alpha", "beta"])

    def test_requires_multiple_json_objects(self):
        with self.assertRaises(ValueError):
            infer_contract_from_samples([{"a": 1}])


if __name__ == "__main__":
    unittest.main()
