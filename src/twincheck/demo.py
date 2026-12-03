"""Self-contained regression demo used by twincheck demo."""
from __future__ import annotations
import hashlib
import http.server
import json
import threading
from typing import Any
from .contract import CompatibilityContract, OutputContract
from .stateful_http import run_http_sequence_comparison

_SEQUENCE: dict[str, Any] = {
    "schema_version": 1,
    "name": "shopping-cart-read-regression",
    "steps": [
        {"name": "create-cart", "method": "POST", "path": "/carts",
         "body": {"currency": "USD"}, "capture": {"cart_id": "/body/id"}},
        {"name": "add-item", "method": "POST", "path": "/carts/{{cart_id}}/items",
         "body": {"sku": "demo-sku", "quantity": 2}, "depends_on": ["create-cart"]},
        {"name": "read-cart-first", "method": "GET", "path": "/carts/{{cart_id}}",
         "depends_on": ["add-item"]},
        {"name": "read-cart-again", "method": "GET", "path": "/carts/{{cart_id}}",
         "depends_on": ["read-cart-first"]},
    ],
}
_RESET: dict[str, Any] = {
    "schema_version": 1, "name": "reset-demo-cart",
    "steps": [{"name": "reset", "method": "POST", "path": "/__test/reset"}],
    "health": {"schema_version": 1, "method": "GET", "path": "/__test/state",
               "assertions": [{"pointer": "/body/item_count", "equals": 0}]},
}


def _digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _handler(increment_on_read: bool):
    class CartHandler(http.server.BaseHTTPRequestHandler):
        def _send(self, status: int, body: dict[str, Any], cookie: bool = False) -> None:
            encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            if cookie:
                self.send_header("Set-Cookie", "twincheck-demo=cart; Path=/; HttpOnly")
            self.end_headers()
            self.wfile.write(encoded)

        def _session(self) -> bool:
            return "twincheck-demo=cart" in self.headers.get("Cookie", "")

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            length = int(self.headers.get("Content-Length", "0"))
            try:
                body = json.loads(self.rfile.read(length)) if length else None
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._send(400, {"error": "invalid JSON"})
                return
            if path == "/__test/reset":
                self.server.items = []
                self.server.read_delta = 0
                self._send(200, {"reset": True})
            elif path == "/carts":
                self.server.items = []
                self.server.read_delta = 0
                self._send(201, {"id": "demo-cart", "created": True}, cookie=True)
            elif path == "/carts/demo-cart/items":
                if not self._session():
                    self._send(401, {"error": "missing session"})
                elif not isinstance(body, dict) or type(body.get("quantity")) is not int:
                    self._send(400, {"error": "quantity must be an integer"})
                else:
                    self.server.items.append({"sku": str(body.get("sku", "")), "quantity": body["quantity"]})
                    self._send(200, {"added": True, "count": len(self.server.items)})
            else:
                self._send(404, {"error": "not found"})

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/__test/state":
                self._send(200, {"item_count": len(self.server.items), "read_delta": self.server.read_delta})
            elif path == "/carts/demo-cart":
                if not self._session():
                    self._send(401, {"error": "missing session"})
                    return
                total = sum(item["quantity"] * 3 for item in self.server.items) + self.server.read_delta
                self._send(200, {"id": "demo-cart", "total": total, "item_count": len(self.server.items)})
                if increment_on_read:
                    self.server.read_delta += 1
            else:
                self._send(404, {"error": "not found"})

        def log_message(self, *_args: object) -> None:
            return
    return CartHandler


def _start_server(increment_on_read: bool):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler(increment_on_read))
    server.daemon_threads = True
    server.items = []
    server.read_delta = 0
    thread = threading.Thread(target=server.serve_forever, name="twincheck-demo-http", daemon=True)
    thread.start()
    host, port = server.server_address
    return server, thread, f"http://{host}:{port}"


def run_demo(*, seed: int = 17) -> dict[str, Any]:
    """Run a deterministic regression demo on two ephemeral loopback services."""
    reference, ref_thread, reference_url = _start_server(False)
    candidate, cand_thread, candidate_url = _start_server(True)
    try:
        report = run_http_sequence_comparison(
            reference_url=reference_url, candidate_url=candidate_url,
            sequence=_SEQUENCE, sequence_sha256=_digest(_SEQUENCE),
            reset_sequence=_RESET, reset_sequence_sha256=_digest(_RESET),
            timeout=2.0, repeat=1, max_output_bytes=100_000,
            contract=CompatibilityContract(name="demo-shopping-cart-json",
                                            stdout=OutputContract(mode="json")),
            include_behavior_coverage=True,
        )
    finally:
        for server in (reference, candidate):
            server.shutdown()
            server.server_close()
        ref_thread.join(timeout=2.0)
        cand_thread.join(timeout=2.0)
    report["demo"] = {
        "seed": seed,
        "purpose": "A read-side-effect bug changes the total returned by the second cart read.",
        "expected_finding": True,
        "services": "In-process loopback services on ephemeral ports; no external network access.",
    }
    return report
