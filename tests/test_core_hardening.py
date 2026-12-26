"""Regression tests for v0.14 core hardening: v2 repeat stability, HTTP envelope safety,
multi-value headers, unified wildcard pointers, and value-level secret scrubbing."""

from __future__ import annotations

import base64
import json
import shlex
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from twincheck import (
    CompatibilityContract,
    OutputContract,
    build_agent_verdict,
    compare_commands,
    compare_http,
    compare_sequence,
    contract_from_dict,
    infer_contract,
    write_html_report,
)
from twincheck._pointers import pointer_matches_ignored
from twincheck._privacy import looks_like_secret_value
from twincheck.http.runner import _collect_safe_json_differences
from twincheck.imports import import_har


def _start_server(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}"


class V2RepeatStabilityTests(unittest.TestCase):
    def test_cli_v2_value_rules_and_unordered_arrays_stay_stable_under_repeat(self) -> None:
        script = (
            "import json, sys, uuid, random; "
            "items = ['a', 'b', 'c']; random.shuffle(items); "
            "print(json.dumps({'request_id': str(uuid.uuid4()), 'items': items, 'score': 10.001}))"
        )
        candidate_script = (
            "import json, sys, uuid, random; "
            "items = ['c', 'a', 'b']; random.shuffle(items); "
            "print(json.dumps({'request_id': str(uuid.uuid4()), 'items': items, 'score': 10.004}))"
        )
        contract = contract_from_dict({
            "schema_version": 2,
            "name": "v2-repeat-stability",
            "stdout": {
                "mode": "json",
                "value_rules": {"/request_id": {"type": "uuid"}},
                "unordered_arrays": ["/items"],
                "numeric_tolerances": {"/score": {"absolute": 0.01}},
            },
        })
        report = compare_commands(
            shlex.join([sys.executable, "-c", script]),
            shlex.join([sys.executable, "-c", candidate_script]),
            cases=1,
            input_cases=["ping"],
            repeat=3,
            contract=contract,
        )
        self.assertEqual(report["findings"], [], f"unexpected findings: {report['findings']}")

    def test_cli_v2_numeric_tolerance_breach_across_repeats_flags_instability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            counter_file = Path(tmp) / "count.txt"
            counter_file.write_text("0", encoding="utf-8")
            unstable_script = (
                f"import json, pathlib; p = pathlib.Path({counter_file.as_posix()!r}); "
                "n = int(p.read_text()) + 1; p.write_text(str(n)); "
                "print(json.dumps({'score': 1.0 if n == 1 else 5.0}))"
            )
            stable_script = "import json; print(json.dumps({'score': 1.0}))"
            contract = contract_from_dict({
                "schema_version": 2,
                "name": "v2-tolerance",
                "stdout": {
                    "mode": "json",
                    "numeric_tolerances": {"/score": {"absolute": 0.05}},
                },
            })
            report = compare_commands(
                shlex.join([sys.executable, "-c", stable_script]),
                shlex.join([sys.executable, "-c", unstable_script]),
                cases=1,
                input_cases=["x"],
                repeat=2,
                contract=contract,
            )
            self.assertEqual(len(report["findings"]), 1)
            self.assertIn("candidate_unstable", report["findings"][0]["differences"])
            self.assertNotIn("reference_unstable", report["findings"][0]["differences"])

    def test_stateful_http_v2_value_rules_stay_stable_under_repeat(self) -> None:
        counter = {"ref": 0, "cand": 0}

        def make_handler(side: str):
            class Handler(BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def do_GET(self):
                    counter[side] += 1
                    uid = f"12345678-1234-4234-8234-{counter[side]:012d}"
                    tags = ["x", "y"] if counter[side] % 2 else ["y", "x"]
                    body = json.dumps({"trace_id": uid, "tags": tags}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            return Handler

        ref_server, ref_url = _start_server(make_handler("ref"))
        cand_server, cand_url = _start_server(make_handler("cand"))
        try:
            sequence = {"schema_version": 1, "name": "uuid-repeat", "steps": [{"name": "get", "method": "GET", "path": "/item"}]}
            contract = contract_from_dict({
                "schema_version": 2,
                "name": "stateful-v2-repeat",
                "stdout": {
                    "mode": "json",
                    "value_rules": {"/body/trace_id": {"type": "uuid"}},
                    "unordered_arrays": ["/body/tags"],
                },
            })
            report = compare_sequence(
                ref_url,
                cand_url,
                sequence,
                repeat=3,
                contract=contract,
            )
            self.assertEqual(report["findings"], [], f"unexpected findings: {report['findings']}")
        finally:
            ref_server.shutdown()
            ref_server.server_close()
            cand_server.shutdown()
            cand_server.server_close()


class HttpEnvelopeAndHeaderTests(unittest.TestCase):
    def test_envelope_overflow_preserves_valid_json_when_truncated(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                body = json.dumps({"msg": "a" * 80}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        ref_server, ref_url = _start_server(Handler)
        cand_server, cand_url = _start_server(Handler)
        try:
            report = compare_http(
                ref_url,
                cand_url,
                method="POST",
                path="/echo",
                inputs=[{"ping": True}],
                max_output_bytes=110,
            )
            self.assertEqual(len(report["findings"]), 1)
            finding = report["findings"][0]
            self.assertIn("output_truncated", finding["differences"])
            self.assertNotIn("stdout_invalid_json", finding["differences"])
            ref_envelope = json.loads(finding["reference"]["stdout"])
            self.assertEqual(ref_envelope["status"], 200)
            self.assertTrue(ref_envelope["body"]["truncated"])
        finally:
            ref_server.shutdown()
            ref_server.server_close()
            cand_server.shutdown()
            cand_server.server_close()

    def test_multi_value_response_headers_are_preserved_and_compared(self) -> None:
        def make_handler(tags: list[str]):
            class Handler(BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    _ = self.rfile.read(length)
                    body = b'{"ok":true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    for tag in tags:
                        self.send_header("X-Tag", tag)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            return Handler

        ref_server, ref_url = _start_server(make_handler(["alpha", "shared"]))
        cand_server, cand_url = _start_server(make_handler(["beta", "shared"]))
        try:
            report = compare_http(
                ref_url,
                cand_url,
                method="POST",
                path="/tags",
                inputs=[{}],
                response_headers=["x-tag"],
            )
            self.assertEqual(len(report["findings"]), 1)
            ref_env = json.loads(report["findings"][0]["reference"]["stdout"])
            cand_env = json.loads(report["findings"][0]["candidate"]["stdout"])
            self.assertEqual(ref_env["headers"]["x-tag"], ["alpha", "shared"])
            self.assertEqual(cand_env["headers"]["x-tag"], ["beta", "shared"])
        finally:
            ref_server.shutdown()
            ref_server.server_close()
            cand_server.shutdown()
            cand_server.server_close()


class WildcardPointerAndPrivacyTests(unittest.TestCase):
    def test_wildcard_ignore_pointer_matches_in_safe_diff_collector(self) -> None:
        self.assertTrue(pointer_matches_ignored("/body/items/0/timestamp", ["/body/items/*/timestamp"]))
        self.assertTrue(pointer_matches_ignored("/body/items/3/meta/ts", ["/body/items/*/meta"]))
        self.assertFalse(pointer_matches_ignored("/body/items/0/price", ["/body/items/*/timestamp"]))

        left = {"body": {"items": [{"timestamp": "t1", "price": 10}, {"timestamp": "t2", "price": 20}]}}
        right = {"body": {"items": [{"timestamp": "t9", "price": 10}, {"timestamp": "t8", "price": 99}]}}
        diff_paths = _collect_safe_json_differences(
            left,
            right,
            ignored_paths=["/body/items/*/timestamp"],
        )
        self.assertEqual(diff_paths, ["/body/items/1/price"])

    def test_value_level_secret_scrubbing_across_redacted_surfaces(self) -> None:
        # Build synthetic credential shapes dynamically so static secret scanners do not flag test fixtures.
        fake_jwt = ".".join((
            base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode("ascii").rstrip("="),
            base64.urlsafe_b64encode(b'{"sub":"1234567890"}').decode("ascii").rstrip("="),
            "syntheticTestSignature0123456789",
        ))
        fake_aws = "".join(("AKIA", "0000", "TEST", "0000", "EXMP"))
        fake_bearer = " ".join(("Bearer", "syntheticTestValue123456"))

        self.assertTrue(looks_like_secret_value(fake_jwt))
        self.assertTrue(looks_like_secret_value(fake_aws))
        self.assertTrue(looks_like_secret_value(fake_bearer))
        self.assertFalse(looks_like_secret_value("normal order status ok"))

        report = {
            "schema_version": "1.2",
            "tool": "TwinCheck",
            "reference_command": "python ref.py",
            "candidate_command": "python cand.py",
            "compatibility_contract": CompatibilityContract(stdout=OutputContract(mode="json")).to_dict(),
            "findings": [{
                "case_index": 1,
                "input": "hello",
                "differences": ["stdout"],
                "reference": {"returncode": 0, "stdout": json.dumps({"detail": fake_jwt}), "stderr": ""},
                "candidate": {"returncode": 0, "stdout": json.dumps({"detail": fake_bearer}), "stderr": ""},
            }],
        }
        verdict = build_agent_verdict(report)
        verdict_text = json.dumps(verdict)
        self.assertNotIn(fake_jwt, verdict_text)
        self.assertNotIn(fake_bearer, verdict_text)
        self.assertEqual(verdict["findings"][0]["json_pointer_diffs"][0]["expected"], "<redacted>")
        self.assertEqual(verdict["findings"][0]["json_pointer_diffs"][0]["actual"], "<redacted>")

        _, samples = infer_contract([
            {"detail": fake_jwt, "ok": True},
            {"detail": fake_aws, "ok": True},
        ])
        samples_text = json.dumps(samples)
        self.assertNotIn(fake_jwt, samples_text)
        self.assertNotIn(fake_aws, samples_text)

        with tempfile.TemporaryDirectory() as tmp:
            har_path = Path(tmp) / "traffic.har"
            har_path.write_text(json.dumps({
                "log": {
                    "entries": [{
                        "request": {
                            "method": "POST",
                            "url": "http://127.0.0.1:8000/login",
                            "postData": {
                                "mimeType": "application/json",
                                "text": json.dumps({"note": fake_jwt, "safe": "ok"}),
                            },
                        },
                        "response": {"status": 200, "content": {"text": "{}"}},
                    }]
                }
            }), encoding="utf-8")
            out_seq = Path(tmp) / "seq.json"
            import_har(har_path, out_seq)
            seq_text = out_seq.read_text(encoding="utf-8")
            self.assertNotIn(fake_jwt, seq_text)
            self.assertIn("<redacted>", seq_text)

            html_path = Path(tmp) / "report.html"
            write_html_report(html_path, report)
            html_text = html_path.read_text(encoding="utf-8")
            masked_start = html_text.index("id='masked-view'>")
            masked_end = html_text.index("</pre>", masked_start)
            masked_view = html_text[masked_start:masked_end]
            self.assertNotIn(fake_jwt, masked_view)
            self.assertNotIn(fake_bearer, masked_view)
            self.assertIn("&lt;redacted&gt;", masked_view)


if __name__ == "__main__":
    unittest.main()
