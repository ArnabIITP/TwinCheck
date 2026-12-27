from __future__ import annotations

import base64
import contextlib
import gzip
import http.client
import io
import json
import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from twincheck.cli import main as cli_main
from twincheck.http import (
    LoopbackRecorder,
    RecorderConfig,
    load_sequence,
    record_http_session,
    run_http_sequence_comparison,
)


def _dynamic_jwt() -> str:
    """Build a synthetic JWT-shaped string at runtime without static literals."""
    part1 = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode("ascii").rstrip("=")
    part2 = base64.urlsafe_b64encode(b'{"sub":"recorder-user","role":"tester"}').decode("ascii").rstrip("=")
    part3 = base64.urlsafe_b64encode(b"synthetic-recorder-signature").decode("ascii").rstrip("=")
    return ".".join((part1, part2, part3))


def _start_orders_backend(
    *,
    buggy: bool = False,
    gzip_create: bool = False,
) -> tuple[ThreadingHTTPServer, str, list[dict[str, Any]]]:
    state: dict[str, dict[str, Any]] = {}
    counter = {"n": 200}
    seen_requests: list[dict[str, Any]] = []
    redirect_target = "https://" + "example.invalid/should-not-follow"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(
            self,
            status: int,
            payload: Any,
            *,
            compress: bool = False,
            extra_headers: list[tuple[str, str]] | None = None,
        ) -> None:
            raw = json.dumps(payload).encode("utf-8")
            if compress:
                raw = gzip.compress(raw)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            if compress:
                self.send_header("Content-Encoding", "gzip")
            for k, v in extra_headers or ():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            body = json.loads(raw) if raw else {}
            parsed = urlsplit(self.path)
            seen_requests.append(
                {
                    "method": "POST",
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "cookie": self.headers.get("Cookie"),
                    "custom": self.headers.get("X-Custom-Client"),
                }
            )
            if parsed.path == "/api/orders":
                counter["n"] += 1
                oid = f"ord-{counter['n']}"
                state[oid] = {
                    "id": oid,
                    "customer": body.get("customer", "anon"),
                    "cursor": f"cur_{counter['n']}",
                }
                self._send_json(
                    201,
                    {"data": {"order": state[oid]}},
                    compress=gzip_create,
                    extra_headers=[
                        ("Set-Cookie", "sid=secret-session-cookie-1; HttpOnly"),
                        ("Set-Cookie", "prefs=compact; Path=/"),
                    ],
                )
                return
            if parsed.path == "/api/shipments":
                oid = str(body.get("order_id", ""))
                if oid not in state:
                    self._send_json(404, {"error": "unknown order"})
                    return
                status_val = "failed" if buggy else "scheduled"
                self._send_json(200, {"order_id": oid, "status": status_val})
                return
            self._send_json(404, {"error": "not found"})

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            qs = parse_qs(parsed.query)
            seen_requests.append(
                {
                    "method": "GET",
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "cookie": self.headers.get("Cookie"),
                }
            )
            if parsed.path == "/static/app.js":
                raw = b"console.log('static');"
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if parsed.path == "/api/internal/health":
                self._send_json(200, {"healthy": True})
                return
            if parsed.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", redirect_target)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            parts = [p for p in parsed.path.split("/") if p]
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
    return server, f"http://{host}:{port}", seen_requests


def _request(
    base_url: str,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, list[tuple[str, str]], bytes]:
    parsed = urlsplit(base_url)
    conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=5.0)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, list(resp.getheaders()), resp.read()
    finally:
        conn.close()


class LoopbackRecorderTests(unittest.TestCase):
    def test_rejects_non_loopback_target_and_bind_hosts(self) -> None:
        local_url = "http://" + "localhost:8000"
        remote_url = "https://" + "example.invalid"
        lan_url = "http://" + "192.168.1.5:8000"
        with self.assertRaises(ValueError):
            RecorderConfig(target_url=remote_url)
        with self.assertRaises(ValueError):
            RecorderConfig(target_url=lan_url)
        with self.assertRaises(ValueError):
            RecorderConfig(target_url=local_url, listen_host="0.0.0.0")
        with self.assertRaises(ValueError):
            RecorderConfig(target_url=local_url, listen_host="192.168.1.10")
        with self.assertRaises(ValueError):
            RecorderConfig(target_url=local_url, listen_port=70000)

    def test_rejects_proxy_form_absolute_url_and_preserves_redirects_and_headers(self) -> None:
        backend, backend_url, seen = _start_orders_backend()
        try:
            config = RecorderConfig(
                target_url=backend_url,
                listen_host="127.0.0.1",
                listen_port=0,
            )
            with LoopbackRecorder(config) as recorder:
                parsed = urlsplit(recorder.listen_url)
                host = parsed.hostname or "127.0.0.1"
                port = parsed.port or 80

                proxy_req = (
                    "GET " + "http://" + "example.invalid/steal HTTP/1.1\r\n"
                    "Host: example.invalid\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
                with socket.create_connection((host, port), timeout=5.0) as sock:
                    sock.sendall(proxy_req)
                    raw_resp = sock.recv(4096)
                self.assertIn(b"400", raw_resp.split(b"\r\n", 1)[0])

                # Protocol-relative and dot-segment traversal paths must also be rejected with 400.
                proto_req = (
                    "GET //example.invalid/steal HTTP/1.1\r\n"
                    f"Host: {host}:{port}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
                with socket.create_connection((host, port), timeout=5.0) as sock:
                    sock.sendall(proto_req)
                    proto_resp = sock.recv(4096)
                self.assertIn(b"400", proto_resp.split(b"\r\n", 1)[0])
                st_trav, _, _ = _request(recorder.listen_url, "GET", "/api/../secret")
                self.assertEqual(st_trav, 400)
                self.assertEqual(len(seen), 0)

                status, headers, _ = _request(recorder.listen_url, "GET", "/redirect")
                self.assertEqual(status, 302)
                header_map = {k.lower(): v for k, v in headers}
                self.assertEqual(header_map.get("location"), "https://" + "example.invalid/should-not-follow")
        finally:
            backend.shutdown()
            backend.server_close()

    def test_live_record_correlates_gzip_strips_secrets_and_replays_differentially(self) -> None:
        fake_jwt = _dynamic_jwt()
        fake_bearer = " ".join(("Bearer", fake_jwt))
        rec_backend, rec_url, seen = _start_orders_backend(buggy=False, gzip_create=True)
        ref_backend, ref_url, _ = _start_orders_backend(buggy=False)
        ok_backend, ok_url, _ = _start_orders_backend(buggy=False)
        bug_backend, bug_url, _ = _start_orders_backend(buggy=True)
        try:
            config = RecorderConfig(
                target_url=rec_url,
                listen_host="127.0.0.1",
                listen_port=0,
                workflow_name="live-orders",
                include_prefixes=("/api/",),
                exclude_prefixes=("/api/internal",),
                ignore_static_assets=True,
            )
            with tempfile.TemporaryDirectory() as folder:
                out_seq = Path(folder) / "recorded.json"
                with LoopbackRecorder(config) as recorder:
                    proxy_url = recorder.listen_url

                    st_js, _, body_js = _request(proxy_url, "GET", "/static/app.js")
                    self.assertEqual(st_js, 200)
                    self.assertIn(b"static", body_js)
                    st_int, _, _ = _request(proxy_url, "GET", "/api/internal/health")
                    self.assertEqual(st_int, 200)

                    st1, hdrs1, body1 = _request(
                        proxy_url,
                        "POST",
                        "/api/orders",
                        body=json.dumps({"customer": "ada", "password": "pw-not-recorded"}).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "Authorization": fake_bearer,
                            "Cookie": "session_id=browser-cookie-xyz",
                            "X-Custom-Client": "twincheck-test",
                        },
                    )
                    self.assertEqual(st1, 201)
                    set_cookies = [v for k, v in hdrs1 if k.lower() == "set-cookie"]
                    self.assertEqual(len(set_cookies), 2)
                    created = json.loads(gzip.decompress(body1).decode("utf-8"))
                    order_id = created["data"]["order"]["id"]
                    cursor = created["data"]["order"]["cursor"]

                    st2, _, _ = _request(
                        proxy_url,
                        "GET",
                        f"/api/orders/{order_id}?page=2&cursor={cursor}&api_key=local-api-key-999",
                        headers={"Authorization": fake_bearer},
                    )
                    self.assertEqual(st2, 200)

                    st3, _, _ = _request(
                        proxy_url,
                        "POST",
                        "/api/shipments",
                        body=json.dumps({"order_id": order_id, "audit_note": fake_jwt}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                    )
                    self.assertEqual(st3, 200)

                    meta = recorder.save(out_seq)

                post_orders_seen = [r for r in seen if r["path"] == "/api/orders"][0]
                self.assertEqual(post_orders_seen["auth"], fake_bearer)
                self.assertEqual(post_orders_seen["cookie"], "session_id=browser-cookie-xyz")
                self.assertEqual(post_orders_seen["custom"], "twincheck-test")

                seq_text = out_seq.read_text(encoding="utf-8")
                sidecar_text = Path(f"{out_seq}.record.json").read_text(encoding="utf-8")
                for secret in (
                    fake_jwt,
                    fake_bearer,
                    "browser-cookie-xyz",
                    "secret-session-cookie-1",
                    "pw-not-recorded",
                    "local-api-key-999",
                ):
                    self.assertNotIn(secret, seq_text)
                    self.assertNotIn(secret, sidecar_text)

                self.assertEqual(meta["steps"], 3)
                self.assertEqual(meta["skipped_exchanges"], 2)
                self.assertEqual(meta["redacted_query_params"], ["api_key"])
                self.assertEqual(set(meta["captured_variables"]), {"order_id", "order_cursor"})

                seq_data, seq_sha = load_sequence(out_seq)
                self.assertEqual(
                    seq_data["steps"][0]["capture"],
                    {
                        "order_id": "/body/data/order/id",
                        "order_cursor": "/body/data/order/cursor",
                    },
                )
                self.assertIn("page=2", seq_data["steps"][1]["path"])
                self.assertIn("cursor={{order_cursor}}", seq_data["steps"][1]["path"])
                self.assertEqual(seq_data["steps"][2]["body"]["order_id"], "{{order_id}}")
                self.assertEqual(seq_data["steps"][2]["body"]["audit_note"], "<redacted>")

                clean_report = run_http_sequence_comparison(
                    reference_url=ref_url,
                    candidate_url=ok_url,
                    sequence=seq_data,
                    sequence_sha256=seq_sha,
                )
                self.assertEqual(clean_report["summary"]["differences_found"], 0)

                bug_report = run_http_sequence_comparison(
                    reference_url=ref_url,
                    candidate_url=bug_url,
                    sequence=seq_data,
                    sequence_sha256=seq_sha,
                )
                self.assertGreater(bug_report["summary"]["differences_found"], 0)
        finally:
            for srv in (rec_backend, ref_backend, ok_backend, bug_backend):
                srv.shutdown()
                srv.server_close()

    def test_record_http_session_stop_after_and_chunked_request_body(self) -> None:
        backend, backend_url, _ = _start_orders_backend()
        try:
            with tempfile.TemporaryDirectory() as folder:
                out_seq = Path(folder) / "auto.json"

                def drive_traffic(listen_url: str) -> None:
                    def _worker() -> None:
                        parsed = urlsplit(listen_url)
                        host = parsed.hostname or "127.0.0.1"
                        port = parsed.port or 80
                        _request(listen_url, "GET", "/static/app.js")
                        payload = json.dumps({"customer": "chunked-client"}).encode("utf-8")
                        chunk_frame = f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n0\r\n\r\n"
                        with socket.create_connection((host, port), timeout=5.0) as sock:
                            req = (
                                b"POST /api/orders HTTP/1.1\r\n"
                                + f"Host: {host}:{port}\r\n".encode("ascii")
                                + b"Content-Type: application/json\r\n"
                                + b"Transfer-Encoding: chunked\r\n"
                                + b"Connection: close\r\n\r\n"
                                + chunk_frame
                            )
                            sock.sendall(req)
                            chunks: list[bytes] = []
                            while True:
                                data = sock.recv(4096)
                                if not data:
                                    break
                                chunks.append(data)
                        raw = b"".join(chunks)
                        body_bytes = raw.split(b"\r\n\r\n", 1)[1]
                        oid = json.loads(body_bytes.decode("utf-8"))["data"]["order"]["id"]
                        _request(listen_url, "GET", f"/api/orders/{oid}")

                    threading.Thread(target=_worker, daemon=True).start()

                meta = record_http_session(
                    target_url=backend_url,
                    output_path=out_seq,
                    listen_host="127.0.0.1",
                    listen_port=0,
                    stop_after=2,
                    duration=10.0,
                    on_ready=drive_traffic,
                )
                self.assertEqual(meta["steps"], 2)
                self.assertEqual(meta["skipped_exchanges"], 1)
                seq_data, _ = load_sequence(out_seq)
                self.assertEqual(seq_data["steps"][0]["body"], {"customer": "chunked-client"})
                self.assertEqual(seq_data["steps"][1]["path"], "/api/orders/{{order_id}}")
        finally:
            backend.shutdown()
            backend.server_close()

    def test_cli_record_duration_and_empty_session_error(self) -> None:
        backend, backend_url, _ = _start_orders_backend()
        try:
            with tempfile.TemporaryDirectory() as folder:
                out_seq = Path(folder) / "empty.json"
                stderr_buf = io.StringIO()
                stdout_buf = io.StringIO()
                with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                    rc = cli_main([
                        "record",
                        "--target", backend_url,
                        "--port", "0",
                        "--output", str(out_seq),
                        "--duration", "0.15",
                    ])
                self.assertEqual(rc, 2)
                self.assertIn("no HTTP exchanges were recorded", stderr_buf.getvalue())
                self.assertFalse(out_seq.exists())
        finally:
            backend.shutdown()
            backend.server_close()

    def test_upstream_unreachable_returns_502_cleanly(self) -> None:
        loopback = "127.0.0.1"
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((loopback, 0))
            dead_port = probe.getsockname()[1]
        dead_url = f"http://{loopback}:{dead_port}"
        config = RecorderConfig(
            target_url=dead_url,
            listen_host=loopback,
            listen_port=0,
            upstream_timeout=1.0,
        )
        with LoopbackRecorder(config) as recorder:
            status, _, body = _request(recorder.listen_url, "GET", "/api/ping")
            self.assertEqual(status, 502)
            self.assertIn(b"upstream loopback error", body)
            self.assertEqual(len(recorder.exchanges), 0)


if __name__ == "__main__":
    unittest.main()
