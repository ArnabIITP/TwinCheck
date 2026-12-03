from __future__ import annotations
import tempfile
import unittest
from pathlib import Path
from twincheck.demo import run_demo
from twincheck.html_report import write_html_report


class DemoReportTests(unittest.TestCase):
    def test_demo_detects_second_read_regression(self):
        report = run_demo(seed=17)
        self.assertTrue(report["findings"])
        self.assertEqual(report["demo"]["seed"], 17)
        finding = report["findings"][0]
        second = next(step for step in finding["step_results"] if step["name"] == "read-cart-again")
        self.assertTrue(second["differences"])

    def test_html_is_self_contained_and_includes_both_evidence_views(self):
        report = run_demo()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "report.html"
            write_html_report(path, report)
            content = path.read_text(encoding="utf-8")
            self.assertIn("Contract-masked view", content)
            self.assertIn("Raw observations", content)
            self.assertIn("masked-toggle", content)
            self.assertIn("raw-toggle", content)
            self.assertIn("Execution timeline", content)
            self.assertNotIn("<script src=", content)


    def test_masked_html_view_redacts_secret_keys_without_contract_rules(self):
        from twincheck.html_report import _masked

        report = {
            "findings": [{
                "reference": {"stdout": '{"user":"demo","password":"plain-secret","nested":{"access_token":"token-value"}}'},
                "candidate": {"stdout": '{"user":"demo","password":"other-secret","nested":{"access_token":"other-token"}}'},
            }],
        }
        rendered = str(_masked(report))
        for value in ("plain-secret", "other-secret", "token-value", "other-token"):
            self.assertNotIn(value, rendered)
        self.assertIn("<redacted>", rendered)

    def test_masked_html_view_redacts_json_encoded_cli_inputs(self):
        from twincheck.html_report import _masked

        report = {
            "findings": [{
                "input": '{"email":"person@example.test","password":"plain-input-secret",'
                         '"profile":{"api_token":"nested-input-token"},"safe":"keep-me"}'
            }]
        }
        masked = _masked(report)
        rendered = str(masked)
        self.assertNotIn("plain-input-secret", rendered)
        self.assertNotIn("nested-input-token", rendered)
        self.assertIn("<redacted>", rendered)
        self.assertIn("keep-me", rendered)

    def test_masked_html_view_applies_wildcards_and_value_rules(self):
        from twincheck.html_report import _masked

        report = {
            "compatibility_contract": {
                "stdout": {
                    "mode": "json",
                    "ignore_paths": ["/items/*/nonce"],
                    "value_rules": {"/items/*/id": {"type": "uuid"}},
                },
                "stderr": {"mode": "exact"},
            },
            "executions": [{
                "reference": {"stdout": '{"items":[{"id":"secret-uuid","nonce":"n1","value":1}]}', "stderr": ""},
                "candidate": {"stdout": '{"items":[{"id":"other-uuid","nonce":"n2","value":1}]}', "stderr": ""},
            }],
            "findings": [],
        }
        masked = _masked(report)
        masked_text = str(masked)
        self.assertNotIn("secret-uuid", masked_text)
        self.assertNotIn("other-uuid", masked_text)
        self.assertNotIn("n1", masked_text)
        self.assertIn("<uuid>", masked_text)
        self.assertIn('"value": 1', masked_text)


if __name__ == "__main__":
    unittest.main()
