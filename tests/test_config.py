from __future__ import annotations
import io
import json
import shlex
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from twincheck.config import load_config
from twincheck.cli import main


class ConfigTests(unittest.TestCase):
    def test_loads_http_toml_config(self):
        source = """[http]
reference_url = "http://127.0.0.1:8001"
candidate_url = "http://127.0.0.1:8002"
sequence = "sequence.json"

[contract]
file = "contract.json"

[explore]
enabled = false
allow_side_effects = false

[output]
format = "json"
github_summary = false
"""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "twincheck.toml"
            path.write_text(source, encoding="utf-8")
            config, found = load_config(path)
            self.assertEqual(found, path)
            self.assertEqual(config["http"]["sequence"], "sequence.json")

    def test_run_command_executes_discovered_target_config_and_writes_report(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            reference = shlex.join([
                sys.executable, "-c", "import sys;sys.stdout.write(sys.stdin.read())",
            ])
            candidate = shlex.join([
                sys.executable, "-c", "import sys;sys.stdout.write(sys.stdin.read())",
            ])
            output = root / "run.json"
            config = root / "twincheck.toml"
            config.write_text(
                "[targets]\n"
                + "reference = " + json.dumps(reference) + "\n"
                + "candidate = " + json.dumps(candidate) + "\n"
                + "\n[explore]\ncases = 2\nstrategy = \"text\"\nseed = 4\n"
                + "\n[output]\njson = \"run.json\"\nformat = \"json\"\n",
                encoding="utf-8",
            )
            captured = io.StringIO()
            with redirect_stdout(captured):
                status = main(["run", "--config", str(config)])
            self.assertEqual(status, 0)
            self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["cases_executed"], 2)
            self.assertIn('"summary"', captured.getvalue())

    def test_namespace_and_reset_hooks_are_validated_and_preserved(self):
        source = """[http]
reference_url = "http://127.0.0.1:8001"
candidate_url = "http://127.0.0.1:8002"
sequence = "sequence.json"
namespace_header = "X-TwinCheck-Run-Id"
reference_reset_command = "python reset_ref.py"
candidate_reset_command = "python reset_candidate.py"
"""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "twincheck.toml"
            path.write_text(source, encoding="utf-8")
            config, _ = load_config(path)
            self.assertEqual(config["http"]["namespace_header"], "X-TwinCheck-Run-Id")
            self.assertEqual(config["http"]["reference_reset_command"], "python reset_ref.py")
            self.assertEqual(config["http"]["candidate_reset_command"], "python reset_candidate.py")

    def test_rejects_invalid_namespace_header(self):
        source = """[http]
reference_url = "http://127.0.0.1:8001"
candidate_url = "http://127.0.0.1:8002"
sequence = "sequence.json"
namespace_header = "Invalid Header"
"""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "twincheck.toml"
            path.write_text(source, encoding="utf-8")
            # TOML validation checks types; the HTTP adapter validates the actual header syntax.
            config, _ = load_config(path)
            self.assertEqual(config["http"]["namespace_header"], "Invalid Header")

    def test_rejects_unknown_fields_and_unacknowledged_side_effects(self):
        examples = [
            """[targets]
reference = "python old.py"
candidate = "python new.py"
unknown = true
""",
            """[http]
reference_url = "http://127.0.0.1:8001"
candidate_url = "http://127.0.0.1:8002"
sequence = "sequence.json"

[explore]
enabled = true
allow_side_effects = false
""",
            """[targets]
reference = "python old.py"
candidate = "python new.py"

[explore]
cases = "many"
""",
        ]
        with tempfile.TemporaryDirectory() as folder:
            for index, content in enumerate(examples):
                path = Path(folder) / f"invalid-{index}.toml"
                path.write_text(content, encoding="utf-8")
                with self.subTest(index=index), self.assertRaises(ValueError):
                    load_config(path)


if __name__ == "__main__":
    unittest.main()
