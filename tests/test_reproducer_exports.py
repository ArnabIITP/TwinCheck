from __future__ import annotations
import json
import tempfile
import unittest
from pathlib import Path
from twincheck.exports import export_finding


class ReproducerExportTests(unittest.TestCase):
    def test_export_cli_finding_to_standalone_pytest(self):
        report = {
            "strategy": "text",
            "reference_command": "python reference.py",
            "candidate_command": "python candidate.py",
            "findings": [{"input": "hello\\n", "differences": ["stdout"]}],
        }
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            report_path = root / "report.json"
            output = root / "test_repro.py"
            report_path.write_text(json.dumps(report), encoding="utf-8")
            export_finding(report_path, format="pytest", output_path=output)
            content = output.read_text(encoding="utf-8")
            self.assertIn("def test_reference_and_candidate_differ", content)
            self.assertNotIn("import twincheck", content)
            compile(content, str(output), "exec")

    def test_markdown_export_redacts_sensitive_json_fields(self):
        report = {
            "strategy": "stateful-http-sequence",
            "compatibility_contract_sha256": "a" * 64,
            "reference_command": "HTTP SEQUENCE http://127.0.0.1:8001",
            "candidate_command": "HTTP SEQUENCE http://127.0.0.1:8002",
            "state_reset": {"sequence_definition": None},
            "findings": [{
                "differences": ["body"],
                "sequence_definition": {"steps": [{
                    "name": "login", "method": "POST", "path": "/login",
                    "body": {"username": "demo", "password": "do-not-export"},
                }]},
            }],
        }
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            report_path, output = root / "report.json", root / "issue.md"
            report_path.write_text(json.dumps(report), encoding="utf-8")
            export_finding(report_path, format="markdown", output_path=output)
            content = output.read_text(encoding="utf-8")
            self.assertIn("<redacted>", content)
            self.assertNotIn("do-not-export", content)


if __name__ == "__main__":
    unittest.main()
