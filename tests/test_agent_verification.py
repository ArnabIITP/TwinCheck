from __future__ import annotations
import unittest
from twincheck.agent_verification import build_agent_verdict


class AgentVerificationTests(unittest.TestCase):
    def test_cli_json_diffs_include_pointer_expected_and_actual(self):
        report = {
            "compatibility_contract": {"stdout": {"mode": "json", "ignore_paths": ["/request_id"]}},
            "findings": [{
                "input": '{"x":1}', "minimized": True, "differences": ["stdout"],
                "reference": {"stdout": '{"value":1,"request_id":"a"}', "stderr": "", "returncode": 0},
                "candidate": {"stdout": '{"value":2,"request_id":"b"}', "stderr": "", "returncode": 0},
            }],
        }
        result = build_agent_verdict(report)
        self.assertEqual(result["verdict"], "behavioral_difference_found")
        self.assertEqual(
            result["findings"][0]["json_pointer_diffs"][0],
            {"pointer": "/value", "expected": 1, "actual": 2},
        )
        self.assertEqual(result["findings"][0]["minimal_reproducer"]["type"], "cli-input")

    def test_stateful_evidence_redacts_sensitive_values(self):
        report = {
            "compatibility_contract": {"stdout": {"mode": "json", "ignore_paths": []}},
            "findings": [{
                "differences": ["body"],
                "sequence_definition": {"steps": [{
                    "name": "login", "method": "POST", "path": "/login",
                    "body": {"password": "secret-value"},
                }]},
                "step_results": [{
                    "name": "login", "method": "POST", "path_template": "/login", "differences": ["body"],
                    "reference": {"stdout": '{"status":200,"body":{"ok":true,"password":"safe"}}'},
                    "candidate": {"stdout": '{"status":200,"body":{"ok":false,"password":"unsafe"}}'},
                }],
            }],
        }
        finding = build_agent_verdict(report)["findings"][0]
        self.assertIn("<redacted>", str(finding["minimal_reproducer"]))
        self.assertNotIn("secret-value", str(finding["minimal_reproducer"]))
        self.assertNotIn("safe", str(finding["json_pointer_diffs"]))
        self.assertEqual(finding["json_pointer_diffs"][0]["pointer"], "/body/ok")


if __name__ == "__main__":
    unittest.main()
