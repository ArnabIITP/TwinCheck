from __future__ import annotations
import tempfile
import unittest
from pathlib import Path

from twincheck.config import load_config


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
