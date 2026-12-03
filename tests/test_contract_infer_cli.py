from __future__ import annotations
import json
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from twincheck.cli import main


class ContractInferCliTests(unittest.TestCase):
    def test_contract_infer_repeatedly_runs_reference_and_writes_sample_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            script = root / "reference.py"
            script.write_text(
                "import json, uuid\\nprint(json.dumps({'id':str(uuid.uuid4()),'stable':1}))\\n",
                encoding="utf-8",
            )
            contract_path = root / "compatibility-contract.json"
            samples_path = root / "samples.json"
            command = shlex.join([sys.executable, str(script)])
            status = main([
                "contract", "infer", "--reference", command, "--runs", "3",
                "--output", str(contract_path), "--samples-output", str(samples_path),
            ])
            self.assertEqual(status, 0)
            contract = json.loads(contract_path.read_text(encoding="utf-8"))
            samples = json.loads(samples_path.read_text(encoding="utf-8"))
            self.assertEqual(contract["schema_version"], 2)
            self.assertEqual(contract["stdout"]["value_rules"]["/id"]["type"], "uuid")
            self.assertEqual(samples["observation_count"], 3)
            self.assertIn("/id", samples["inferred_samples"])


if __name__ == "__main__":
    unittest.main()
