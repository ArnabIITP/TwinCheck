from __future__ import annotations

import base64
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from twincheck.http import RecordedExchange, correlate_exchanges, load_sequence, run_http_sequence_comparison
from twincheck.imports import import_har


def _dynamic_jwt() -> str:
    """Build a synthetic JWT-shaped string at runtime without static literals."""
    part1 = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode("ascii").rstrip("=")
    part2 = base64.urlsafe_b64encode(b'{"sub":"user-1","scope":"demo"}').decode("ascii").rstrip("=")
    part3 = base64.urlsafe_b64encode(b"synthetic-signature-bytes").decode("ascii").rstrip("=")
    return ".".join((part1, part2, part3))


def _start_order_server(*, buggy: bool = False) -> tuple[ThreadingHTTPServer, str]:
    state: dict[str, dict[str, Any]] = {}
    counter = {"n": 1000}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            body = json.loads(raw)
            parsed = urlsplit(self.path)
            if parsed.path == "/api/orders":
                counter["n"] += 1
                oid = f"ord-{counter['n']}"
                state[oid] = {
                    "id": oid,
                    "customer": body.get("customer", "anon"),
                    "items": [],
                    "cursor": f"cur_{counter['n']}",
                }
                self._send_json(201, {"data": {"order": state[oid]}})
                return
            if parsed.path == "/api/shipments":
                oid = str(body.get("order_id", ""))
                order = state.get(oid)
                if order is None:
                    self._send_json(404, {"error": "missing order"})
                    return
                status_val = "delayed" if buggy else "scheduled"
                self._send_json(200, {"order_id": oid, "status": status_val})
                return
            self._send_json(404, {"error": "not found"})

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            qs = parse_qs(parsed.query)
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "orders":
                order = state.get(parts[2])
                if order is None:
                    self._send_json(404, {"error": "not found"})
                    return
                self._send_json(
                    200,
                    {
                        "order": order,
                        "page": qs.get("page", ["1"])[0],
                        "cursor_echo": qs.get("cursor", [""])[0],
                    },
                )
                return
            self._send_json(404, {"error": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


class CorrelatorTests(unittest.TestCase):
    def test_nested_response_handle_correlates_across_path_query_and_body(self) -> None:
        exchanges = [
            RecordedExchange(
                method="POST",
                path="/orders",
                request_body={"customer": "ada"},
                response_status=201,
                response_body={"data": {"order": {"id": "ord-9981", "cursor": "cur_abc123"}}},
            ),
            RecordedExchange(
                method="GET",
                path="/orders/ord-9981",
                query=(("page", "2"), ("cursor", "cur_abc123"), ("status", "open")),
                response_status=200,
                response_body={"ok": True},
            ),
            RecordedExchange(
                method="POST",
                path="/shipments",
                request_body={"order_id": "ord-9981", "priority": "fast"},
                response_status=200,
                response_body={"shipped": True},
            ),
        ]
        workflow = correlate_exchanges(exchanges, workflow_name="orders-flow", step_prefix="step")
        steps = workflow.sequence["steps"]
        self.assertEqual(len(steps), 3)
        self.assertEqual(
            steps[0]["capture"],
            {
                "order_id": "/body/data/order/id",
                "order_cursor": "/body/data/order/cursor",
            },
        )
        self.assertEqual(
            steps[1]["path"],
            "/orders/{{order_id}}?page=2&cursor={{order_cursor}}&status=open",
        )
        self.assertEqual(steps[1]["depends_on"], ["step-1"])
        self.assertEqual(steps[2]["body"], {"order_id": "{{order_id}}", "priority": "fast"})
        self.assertEqual(steps[2]["depends_on"], ["step-1"])
        self.assertEqual(workflow.captured_variables, ("order_id", "order_cursor"))

    def test_integer_id_correlation_preserves_handle_key_and_avoids_short_false_positives(self) -> None:
        exchanges = [
            RecordedExchange(
                method="POST",
                path="/items",
                request_body={"name": "widget"},
                response_status=201,
                response_body={"id": 42},
            ),
            RecordedExchange(
                method="GET",
                path="/items/42",
                response_status=200,
                response_body={"id": 42},
            ),
            RecordedExchange(
                method="POST",
                path="/carts",
                request_body={"item_id": 42, "quantity": 42},
                response_status=201,
                response_body={"ok": True},
            ),
        ]
        workflow = correlate_exchanges(exchanges)
        steps = workflow.sequence["steps"]
        self.assertEqual(steps[0]["capture"], {"id": "/body/id"})
        self.assertEqual(steps[1]["path"], "/items/{{id}}")
        self.assertEqual(steps[2]["body"]["item_id"], "{{id}}")
        # Short integer on a non-handle key must not be falsely correlated.
        self.assertEqual(steps[2]["body"]["quantity"], 42)

    def test_only_referenced_captures_are_emitted(self) -> None:
        exchanges = [
            RecordedExchange(
                method="POST",
                path="/orders",
                response_body={"id": "ord-1001", "internal_ref": "ref-unused-999"},
            ),
            RecordedExchange(
                method="GET",
                path="/orders/ord-1001",
                response_body={"id": "ord-1001"},
            ),
        ]
        workflow = correlate_exchanges(exchanges)
        self.assertEqual(workflow.sequence["steps"][0]["capture"], {"id": "/body/id"})
        self.assertEqual(workflow.captured_variables, ("id",))

    def test_selective_query_redaction_and_secret_value_scrubbing(self) -> None:
        fake_jwt = _dynamic_jwt()
        fake_bearer = " ".join(("Bearer", "tok" + "en_value_1234567890"))
        exchanges = [
            RecordedExchange(
                method="POST",
                path="/sessions",
                query=(
                    ("page", "1"),
                    ("api_key", "local-key-xyz"),
                    ("note", fake_jwt),
                    ("filter", "active"),
                ),
                request_body={
                    "password": "user-pw-123",
                    "comment": fake_jwt,
                    "auth_echo": fake_bearer,
                    "safe": "hello",
                },
                response_body={
                    "id": "sess-7788",
                    "session_token": fake_jwt,
                    "ref": fake_jwt,
                },
            ),
            RecordedExchange(
                method="GET",
                path="/sessions/sess-7788",
                query=(("ref", fake_jwt), ("view", "compact")),
                response_body={"status": "ok"},
            ),
        ]
        workflow = correlate_exchanges(exchanges)
        serialized = json.dumps(workflow.sequence)
        self.assertNotIn(fake_jwt, serialized)
        self.assertNotIn(fake_bearer, serialized)
        self.assertNotIn("local-key-xyz", serialized)
        self.assertNotIn("user-pw-123", serialized)
        self.assertEqual(workflow.redacted_query_params, ("api_key", "note", "ref"))
        self.assertIn("page=1", workflow.sequence["steps"][0]["path"])
        self.assertIn("filter=active", workflow.sequence["steps"][0]["path"])
        self.assertIn("view=compact", workflow.sequence["steps"][1]["path"])
        self.assertEqual(workflow.sequence["steps"][0]["body"]["safe"], "hello")
        self.assertEqual(workflow.sequence["steps"][0]["body"]["comment"], "<redacted>")
        self.assertEqual(workflow.sequence["steps"][0]["body"]["auth_echo"], "<redacted>")
        # Secret values in response must never be captured.
        self.assertEqual(workflow.sequence["steps"][0]["capture"], {"id": "/body/id"})

        strict = correlate_exchanges(exchanges, redact_all_query=True)
        self.assertNotIn("page=1", strict.sequence["steps"][0]["path"])
        self.assertNotIn("view=compact", strict.sequence["steps"][1]["path"])
        self.assertIn("page", strict.redacted_query_params)
        self.assertIn("view", strict.redacted_query_params)

    def test_static_asset_prefix_filtering_and_max_steps(self) -> None:
        exchanges = [
            RecordedExchange(method="OPTIONS", path="/api/items"),
            RecordedExchange(method="GET", path="/assets/app.js"),
            RecordedExchange(
                method="GET",
                path="/api/avatar",
                response_headers={"content-type": "image/webp"},
            ),
            RecordedExchange(method="GET", path="/health"),
            RecordedExchange(method="GET", path="/api/internal/metrics"),
            RecordedExchange(method="GET", path="/api/v1/items"),
            RecordedExchange(method="POST", path="/api/v1/orders"),
            RecordedExchange(method="GET", path="/api/v1/orders"),
        ]
        workflow = correlate_exchanges(
            exchanges,
            include_prefixes=("/api/",),
            exclude_prefixes=("/api/internal",),
            ignore_static_assets=True,
            max_steps=2,
        )
        self.assertEqual(len(workflow.sequence["steps"]), 2)
        self.assertEqual(
            [s["path"] for s in workflow.sequence["steps"]],
            ["/api/v1/items", "/api/v1/orders"],
        )
        self.assertEqual(workflow.skipped_exchanges, 5)
        self.assertEqual(workflow.truncated_exchanges, 1)

        with_assets = correlate_exchanges(
            exchanges[:3],
            ignore_static_assets=False,
        )
        # OPTIONS is still skipped, static JS and image/webp are retained.
        self.assertEqual(len(with_assets.sequence["steps"]), 2)

    def test_untrusted_path_segments_sanitize_braces_and_spaces(self) -> None:
        exchanges = [
            RecordedExchange(method="GET", path="/search/hello world/{{injected}}"),
        ]
        workflow = correlate_exchanges(exchanges)
        self.assertEqual(
            workflow.sequence["steps"][0]["path"],
            "/search/hello%20world/%7B%7Binjected%7D%7D",
        )

    def test_empty_filtered_workflow_raises_clear_error(self) -> None:
        exchanges = [RecordedExchange(method="GET", path="/static/logo.png")]
        with self.assertRaisesRegex(ValueError, "no eligible HTTP exchanges"):
            correlate_exchanges(exchanges)

    def test_end_to_end_correlated_har_sequence_replays_live(self) -> None:
        origin = "http://localhost:9999"
        archive = {
            "log": {
                "entries": [
                    {
                        "request": {"method": "GET", "url": origin + "/static/bundle.js"},
                        "response": {"status": 200, "content": {"mimeType": "application/javascript", "text": ""}},
                    },
                    {
                        "request": {
                            "method": "POST",
                            "url": origin + "/api/orders",
                            "postData": {
                                "mimeType": "application/json",
                                "text": json.dumps({"customer": "ada"}),
                            },
                        },
                        "response": {
                            "status": 201,
                            "content": {
                                "mimeType": "application/json",
                                "text": json.dumps({"data": {"order": {"id": "ord-5555", "cursor": "cur_5555"}}}),
                            },
                        },
                    },
                    {
                        "request": {
                            "method": "GET",
                            "url": origin + "/api/orders/ord-5555?page=2&cursor=cur_5555",
                        },
                        "response": {
                            "status": 200,
                            "content": {"mimeType": "application/json", "text": json.dumps({"ok": True})},
                        },
                    },
                    {
                        "request": {
                            "method": "POST",
                            "url": origin + "/api/shipments",
                            "postData": {
                                "mimeType": "application/json",
                                "text": json.dumps({"order_id": "ord-5555"}),
                            },
                        },
                        "response": {
                            "status": 200,
                            "content": {"mimeType": "application/json", "text": json.dumps({"status": "scheduled"})},
                        },
                    },
                ]
            }
        }
        ref_server, ref_url = _start_order_server(buggy=False)
        ok_server, ok_url = _start_order_server(buggy=False)
        bug_server, bug_url = _start_order_server(buggy=True)
        try:
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                har_path = root / "session.har"
                seq_path = root / "sequence.json"
                har_path.write_text(json.dumps(archive), encoding="utf-8")
                notes = import_har(har_path, seq_path)
                self.assertEqual(notes["steps"], 3)
                self.assertEqual(notes["skipped_entries"], 1)

                loaded_seq, loaded_sha = load_sequence(seq_path)
                clean_report = run_http_sequence_comparison(
                    reference_url=ref_url,
                    candidate_url=ok_url,
                    sequence=loaded_seq,
                    sequence_sha256=loaded_sha,
                )
                self.assertEqual(clean_report["summary"]["differences_found"], 0)

                bug_report = run_http_sequence_comparison(
                    reference_url=ref_url,
                    candidate_url=bug_url,
                    sequence=loaded_seq,
                    sequence_sha256=loaded_sha,
                )
                self.assertGreater(bug_report["summary"]["differences_found"], 0)
        finally:
            ref_server.shutdown()
            ref_server.server_close()
            ok_server.shutdown()
            ok_server.server_close()
            bug_server.shutdown()
            bug_server.server_close()


if __name__ == "__main__":
    unittest.main()
