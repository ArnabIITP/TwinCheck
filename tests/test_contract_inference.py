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
        rules = dict(contract.stdout.value_rules)
        self.assertEqual(rules["/id"].type, "uuid")
        self.assertEqual(rules["/created"].type, "iso8601")
        self.assertEqual(contract.stdout.ignore_paths, ())
        self.assertEqual(samples["observation_count"], 2)

    def test_unrecognized_varying_fields_are_ignored_and_samples_retained(self):
        contract, samples = infer_contract_from_samples([
            {"body": {"request_id": "req-1", "token": "alpha"}, "headers": {"x-trace": "one"}},
            {"body": {"request_id": "req-2", "token": "beta"}, "headers": {"x-trace": "two"}},
        ])
        self.assertEqual(contract.stdout.ignore_paths, ("/body/request_id", "/body/token", "/headers/x-trace"))
        self.assertEqual(samples["inferred_samples"]["/body/request_id"], ["req-1", "req-2"])
        self.assertEqual(samples["inferred_samples"]["/body/token"], ["<redacted>", "<redacted>"])
        self.assertNotIn("observations", samples)
        self.assertNotIn("alpha", str(samples))
        self.assertNotIn("beta", str(samples))

    def test_nested_secret_values_are_redacted_in_composite_samples(self):
        _, samples = infer_contract_from_samples([
            {"payload": {"display": {"secret": "alpha", "public": "one"}}},
            {"payload": {"display": {"secret": "beta", "public": "two"}}},
        ])
        self.assertNotIn("alpha", str(samples))
        self.assertNotIn("beta", str(samples))
        self.assertEqual(samples["inferred_samples"]["/payload/display/secret"], ["<redacted>", "<redacted>"])

    def test_requires_multiple_json_objects(self):
        with self.assertRaises(ValueError):
            infer_contract_from_samples([{"a": 1}])


if __name__ == "__main__":
    unittest.main()
