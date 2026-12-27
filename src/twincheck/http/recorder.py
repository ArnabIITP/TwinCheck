"""Loopback-only HTTP reverse-proxy recorder for TwinCheck stateful workflows.

Proxies requests from a local loopback listen socket to a validated loopback
target origin, records normalized exchanges in memory without persisting
request headers or session cookies, and compiles the session through the shared
correlator into a validated, secret-redacted TwinCheck sequence.
"""
from __future__ import annotations

import gzip
import http.client
import io
import json
import re
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, NoReturn, Sequence
from urllib.parse import parse_qsl, urlsplit

from ..http_engine import validate_local_base_url
from .correlator import (
    CorrelatedWorkflow,
    RecordedExchange,
    correlate_exchanges,
    is_static_asset,
    should_include_path,
)
from .sequence import _MAX_SEQUENCE_STEPS

_CANONICAL_LOOPBACK_HOSTS: dict[str, str] = {
    "127.0.0.1": "127.0.0.1",
    "localhost": "localhost",
    "::1": "::1",
}

_HOP_BY_HOP_HEADERS: frozenset[str] = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
})

_CORRELATABLE_METHODS: frozenset[str] = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_ALLOWED_PROXY_METHODS: dict[str, str] = {
    m: m for m in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
}
_ORIGIN_FORM_TARGET_RE = re.compile(r"^/(?:[^/\x00-\x20\x7f#\\][^\x00-\x20\x7f#\\]*)?$")
_DEFAULT_MAX_BODY_BYTES = 1_000_000
_MAX_PROXY_BODY_BYTES = 10_000_000
_DEFAULT_MAX_EXCHANGES = 500


def _reject_nonstandard_json_constant(value: str) -> NoReturn:
    raise ValueError(f"non-standard JSON constant {value!r}")


def validate_listen_host(host: str) -> str:
    """Accept loopback bind addresses only; never expose the recorder off-host."""
    normalized = host.strip().lower()
    canonical = _CANONICAL_LOOPBACK_HOSTS.get(normalized)
    if canonical is None:
        raise ValueError(
            "--host must be localhost, 127.0.0.1, or ::1; non-loopback bind addresses are not allowed"
        )
    return canonical


def validate_listen_port(port: int) -> int:
    """Validate a TCP listen port (0 allows OS ephemeral port selection)."""
    if isinstance(port, bool) or not isinstance(port, int) or port < 0 or port > 65535:
        raise ValueError("--port must be an integer between 0 and 65535")
    return port


def _canonical_target_parts(target_url: str) -> tuple[str, str, str, int, str]:
    normalized_url = validate_local_base_url(target_url, label="--target")
    parsed = urlsplit(normalized_url)
    scheme = parsed.scheme.lower()
    raw_host = (parsed.hostname or "").lower()
    host = _CANONICAL_LOOPBACK_HOSTS.get(raw_host)
    if host is None:
        raise ValueError("--target must target localhost, 127.0.0.1, or ::1")
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    host_display = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    netloc = host_display if port == default_port else f"{host_display}:{port}"
    return normalized_url, scheme, host, port, netloc


def _sanitize_header_value(value: str) -> str | None:
    if "\r" in value or "\n" in value:
        return None
    return value


def _hop_by_hop_names(headers: Sequence[tuple[str, str]]) -> set[str]:
    names = set(_HOP_BY_HOP_HEADERS)
    for key, value in headers:
        if key.lower() == "connection":
            for token in value.split(","):
                cleaned = token.strip().lower()
                if cleaned:
                    names.add(cleaned)
    return names


def _maybe_decode_json_body(
    raw_body: bytes,
    *,
    content_type: str | None,
    content_encoding: str | None,
    max_body_bytes: int,
) -> Any:
    if not raw_body:
        return None
    payload = raw_body
    encoding = (content_encoding or "").split(",", 1)[0].strip().lower()
    if encoding == "gzip":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw_body)) as gz:
                payload = gz.read(max_body_bytes + 1)
        except (OSError, EOFError, ValueError):
            return None
        if len(payload) > max_body_bytes:
            return None
    elif encoding and encoding != "identity":
        return None
    elif len(payload) > max_body_bytes:
        return None

    mime = (content_type or "").split(";", 1)[0].strip().lower()
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return None
    stripped = text.strip()
    if not stripped:
        return None
    looks_json = "json" in mime or stripped[0] in "{["
    if not looks_json:
        return None
    try:
        return json.loads(stripped, parse_constant=_reject_nonstandard_json_constant)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return None


def _read_bounded_body(stream: http.client.HTTPResponse, *, max_bytes: int) -> tuple[bytes, bool]:
    """Read up to max_bytes from an upstream response; return (data, exceeded)."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(min(65536, max_bytes - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            return b"", True
        chunks.append(chunk)
    return b"".join(chunks), False


def _read_chunked_request_body(rfile: io.BufferedIOBase, *, max_bytes: int) -> tuple[bytes, bool, bool]:
    """Decode an HTTP/1.1 chunked request body with a strict size bound.

    Returns (data, exceeded_limit, malformed).
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        size_line = rfile.readline(1024)
        if not size_line or not size_line.endswith(b"\n"):
            return b"", False, True
        size_token = size_line.split(b";", 1)[0].strip()
        try:
            chunk_size = int(size_token, 16)
        except ValueError:
            return b"", False, True
        if chunk_size < 0:
            return b"", False, True
        if chunk_size == 0:
            while True:
                trailer = rfile.readline(8192)
                if not trailer or trailer in (b"\r\n", b"\n"):
                    break
            return b"".join(chunks), False, False
        if total + chunk_size > max_bytes:
            return b"", True, False
        chunk = rfile.read(chunk_size)
        if len(chunk) != chunk_size:
            return b"", False, True
        crlf = rfile.readline(4)
        if crlf not in (b"\r\n", b"\n"):
            return b"", False, True
        chunks.append(chunk)
        total += chunk_size


@dataclass(frozen=True)
class RecorderConfig:
    """Configuration for a local loopback HTTP recording session."""

    target_url: str
    listen_host: str = "127.0.0.1"
    listen_port: int = 8080
    workflow_name: str = "recorded-workflow"
    include_prefixes: tuple[str, ...] = ()
    exclude_prefixes: tuple[str, ...] = ()
    ignore_static_assets: bool = True
    redact_all_query: bool = False
    max_steps: int = _MAX_SEQUENCE_STEPS
    upstream_timeout: float = 10.0
    max_body_bytes: int = _DEFAULT_MAX_BODY_BYTES
    max_exchanges: int = _DEFAULT_MAX_EXCHANGES
    stop_after: int | None = None

    def __post_init__(self) -> None:
        validate_local_base_url(self.target_url, label="--target")
        validate_listen_host(self.listen_host)
        validate_listen_port(self.listen_port)
        if self.max_steps < 1 or self.max_steps > _MAX_SEQUENCE_STEPS:
            raise ValueError(f"--max-steps must be between 1 and {_MAX_SEQUENCE_STEPS}")
        if self.upstream_timeout <= 0:
            raise ValueError("--timeout must be greater than zero")
        if self.max_body_bytes < 1024 or self.max_body_bytes > _MAX_PROXY_BODY_BYTES:
            raise ValueError(f"max_body_bytes must be between 1024 and {_MAX_PROXY_BODY_BYTES}")
        if self.max_exchanges < 1 or self.max_exchanges > 10_000:
            raise ValueError("max_exchanges must be between 1 and 10000")
        if self.stop_after is not None and self.stop_after < 1:
            raise ValueError("--stop-after must be at least 1")


class _IPv6ThreadingHTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6


class LoopbackRecorder:
    """Thread-safe local loopback reverse-proxy recorder.

    Can be used as a context manager or started/stopped explicitly. Recorded
    exchanges are compiled with ``correlate_exchanges()`` on save/compile.
    """

    def __init__(self, config: RecorderConfig) -> None:
        self.config = config
        (
            self._target_url,
            self._target_scheme,
            self._target_host,
            self._target_port,
            self._target_netloc,
        ) = _canonical_target_parts(config.target_url)
        self._listen_host = validate_listen_host(config.listen_host)
        self._listen_port = validate_listen_port(config.listen_port)
        self._lock = threading.Lock()
        self._exchanges: list[RecordedExchange] = []
        self._dropped_exchanges = 0
        self._eligible_count = 0
        self._stop_event = threading.Event()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def listen_url(self) -> str:
        if self._server is None:
            raise RuntimeError("recorder is not started")
        actual_port = int(self._server.server_address[1])
        host_display = f"[{self._listen_host}]" if ":" in self._listen_host else self._listen_host
        return f"http://{host_display}:{actual_port}"

    @property
    def target_url(self) -> str:
        return self._target_url

    @property
    def exchanges(self) -> tuple[RecordedExchange, ...]:
        with self._lock:
            return tuple(self._exchanges)

    @property
    def dropped_exchanges(self) -> int:
        with self._lock:
            return self._dropped_exchanges

    @property
    def eligible_exchanges(self) -> int:
        with self._lock:
            return self._eligible_count

    @property
    def stop_event(self) -> threading.Event:
        return self._stop_event

    def _is_eligible_exchange(self, exchange: RecordedExchange) -> bool:
        if exchange.method.upper() not in _CORRELATABLE_METHODS:
            return False
        if not exchange.path.startswith("/") or exchange.path.startswith("//"):
            return False
        if self.config.ignore_static_assets and is_static_asset(
            exchange.path,
            exchange.response_headers.get("content-type"),
        ):
            return False
        return should_include_path(
            exchange.path,
            include_prefixes=self.config.include_prefixes,
            exclude_prefixes=self.config.exclude_prefixes,
        )

    def _record_exchange(self, exchange: RecordedExchange) -> None:
        should_signal_stop = False
        with self._lock:
            if len(self._exchanges) >= self.config.max_exchanges:
                self._dropped_exchanges += 1
            else:
                self._exchanges.append(exchange)
                if self._is_eligible_exchange(exchange):
                    self._eligible_count += 1
                    if (
                        self.config.stop_after is not None
                        and self._eligible_count >= self.config.stop_after
                    ):
                        should_signal_stop = True
        if should_signal_stop:
            self._stop_event.set()

    def _build_handler_class(self) -> type[BaseHTTPRequestHandler]:
        recorder = self
        proxy_limit = max(self.config.max_body_bytes, _MAX_PROXY_BODY_BYTES)

        class _ProxyHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_simple_error(self, status: int, message: str) -> None:
                body = json.dumps({"error": message}).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def _handle_proxy(self) -> None:
                method = _ALLOWED_PROXY_METHODS.get(self.command.upper())
                if method is None:
                    self._send_simple_error(405, "HTTP method is not allowed by recorder")
                    return

                request_parts = self.requestline.split()
                if len(request_parts) >= 2 and request_parts[1].startswith("//"):
                    self._send_simple_error(400, "only origin-form request paths are allowed")
                    return

                raw_target = self.path
                if not _ORIGIN_FORM_TARGET_RE.fullmatch(raw_target):
                    self._send_simple_error(400, "only origin-form request paths are allowed")
                    return

                parsed = urlsplit(raw_target)
                if parsed.scheme or parsed.netloc or ".." in parsed.path.split("/"):
                    self._send_simple_error(400, "invalid request path")
                    return
                req_headers_raw = list(self.headers.items())
                hop_names = _hop_by_hop_names(req_headers_raw)
                te_value = (self.headers.get("Transfer-Encoding") or "").lower()
                raw_req_body = b""
                if "chunked" in te_value:
                    raw_req_body, exceeded, malformed = _read_chunked_request_body(
                        self.rfile,
                        max_bytes=proxy_limit,
                    )
                    if malformed:
                        self._send_simple_error(400, "malformed chunked request body")
                        return
                    if exceeded:
                        self._send_simple_error(413, "request body exceeds recorder limit")
                        return
                else:
                    cl_header = self.headers.get("Content-Length")
                    if cl_header is not None:
                        try:
                            content_length = int(cl_header.strip())
                        except ValueError:
                            self._send_simple_error(400, "invalid Content-Length header")
                            return
                        if content_length < 0:
                            self._send_simple_error(400, "negative Content-Length header")
                            return
                        if content_length > proxy_limit:
                            self._send_simple_error(413, "request body exceeds recorder limit")
                            return
                        if content_length > 0:
                            raw_req_body = self.rfile.read(content_length)

                forward_headers: dict[str, str] = {"Host": recorder._target_netloc}
                for key, value in req_headers_raw:
                    lower_key = key.lower()
                    if lower_key in hop_names or lower_key in ("host", "content-length"):
                        continue
                    safe_value = _sanitize_header_value(value)
                    if safe_value is not None:
                        forward_headers[key] = safe_value
                if raw_req_body:
                    forward_headers["Content-Length"] = str(len(raw_req_body))
                forward_headers["Connection"] = "close"

                conn: http.client.HTTPConnection
                if recorder._target_scheme == "https":
                    conn = http.client.HTTPSConnection(
                        recorder._target_host,
                        recorder._target_port,
                        timeout=recorder.config.upstream_timeout,
                    )
                else:
                    conn = http.client.HTTPConnection(
                        recorder._target_host,
                        recorder._target_port,
                        timeout=recorder.config.upstream_timeout,
                    )

                try:
                    conn.request(
                        method,
                        raw_target,
                        body=raw_req_body if raw_req_body else None,
                        headers=forward_headers,
                    )
                    upstream_resp = conn.getresponse()
                    resp_status = int(upstream_resp.status)
                    resp_reason = upstream_resp.reason
                    resp_headers_raw = list(upstream_resp.getheaders())
                    if method == "HEAD":
                        raw_resp_body = b""
                        resp_exceeded = False
                    else:
                        raw_resp_body, resp_exceeded = _read_bounded_body(
                            upstream_resp,
                            max_bytes=proxy_limit,
                        )
                except (OSError, http.client.HTTPException) as exc:
                    self._send_simple_error(502, f"upstream loopback error: {exc}")
                    return
                finally:
                    conn.close()

                if resp_exceeded:
                    self._send_simple_error(502, "upstream response exceeded recorder size limit")
                    return

                resp_hop_names = _hop_by_hop_names(resp_headers_raw)
                resp_content_type: str | None = None
                resp_content_encoding: str | None = None
                forward_resp_headers: list[tuple[str, str]] = []
                for key, value in resp_headers_raw:
                    lower_key = key.lower()
                    if lower_key == "content-type" and resp_content_type is None:
                        resp_content_type = value
                    if lower_key == "content-encoding" and resp_content_encoding is None:
                        resp_content_encoding = value
                    if lower_key in resp_hop_names or lower_key == "content-length":
                        continue
                    safe_value = _sanitize_header_value(value)
                    if safe_value is not None:
                        forward_resp_headers.append((key, safe_value))

                req_json = _maybe_decode_json_body(
                    raw_req_body,
                    content_type=self.headers.get("Content-Type"),
                    content_encoding=self.headers.get("Content-Encoding"),
                    max_body_bytes=recorder.config.max_body_bytes,
                )
                resp_json = _maybe_decode_json_body(
                    raw_resp_body,
                    content_type=resp_content_type,
                    content_encoding=resp_content_encoding,
                    max_body_bytes=recorder.config.max_body_bytes,
                )
                minimal_resp_headers: dict[str, str] = {}
                if resp_content_type:
                    minimal_resp_headers["content-type"] = resp_content_type.lower()

                exchange = RecordedExchange(
                    method=method,
                    path=parsed.path or "/",
                    query=tuple(parse_qsl(parsed.query, keep_blank_values=True)),
                    request_body=req_json,
                    response_status=resp_status,
                    response_body=resp_json,
                    response_headers=minimal_resp_headers,
                )
                recorder._record_exchange(exchange)

                self.send_response(resp_status, resp_reason)
                for key, safe_value in forward_resp_headers:
                    self.send_header(key, safe_value)
                self.send_header("Content-Length", str(len(raw_resp_body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if method != "HEAD" and raw_resp_body:
                    self.wfile.write(raw_resp_body)

            def do_GET(self) -> None:
                self._handle_proxy()

            def do_POST(self) -> None:
                self._handle_proxy()

            def do_PUT(self) -> None:
                self._handle_proxy()

            def do_PATCH(self) -> None:
                self._handle_proxy()

            def do_DELETE(self) -> None:
                self._handle_proxy()

            def do_HEAD(self) -> None:
                self._handle_proxy()

            def do_OPTIONS(self) -> None:
                self._handle_proxy()

        return _ProxyHandler

    def start(self) -> str:
        if self._server is not None:
            return self.listen_url
        server_cls: type[ThreadingHTTPServer] = (
            _IPv6ThreadingHTTPServer if self._listen_host == "::1" else ThreadingHTTPServer
        )
        server = server_cls((self._listen_host, self._listen_port), self._build_handler_class())
        server.daemon_threads = True
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.1},
            daemon=True,
            name="twincheck-loopback-recorder",
        )
        self._thread.start()
        return self.listen_url

    def stop(self) -> None:
        server = self._server
        thread = self._thread
        self._stop_event.set()
        if server is not None:
            server.shutdown()
            server.server_close()
            self._server = None
        if thread is not None:
            thread.join(timeout=5.0)
            self._thread = None

    def __enter__(self) -> LoopbackRecorder:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def compile(self) -> CorrelatedWorkflow:
        exchanges = self.exchanges
        if not exchanges:
            raise ValueError("no HTTP exchanges were recorded")
        return correlate_exchanges(
            exchanges,
            workflow_name=self.config.workflow_name,
            step_prefix="rec",
            include_prefixes=self.config.include_prefixes,
            exclude_prefixes=self.config.exclude_prefixes,
            ignore_static_assets=self.config.ignore_static_assets,
            redact_all_query=self.config.redact_all_query,
            max_steps=self.config.max_steps,
        )

    def save(self, output_path: str | Path, *, listen_url: str | None = None) -> dict[str, Any]:
        workflow = self.compile()
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(workflow.sequence, indent=2) + "\n", encoding="utf-8")

        query_note = (
            "All query-string values are replaced with <redacted>."
            if self.config.redact_all_query
            else "Secret-bearing query-string parameters and credential-like values are replaced with <redacted>; non-secret parameters are preserved."
        )
        metadata: dict[str, Any] = {
            "target": self._target_url,
            "listen_url": listen_url or (self.listen_url if self._server is not None else None),
            "sequence": str(out),
            "steps": len(workflow.sequence["steps"]),
            "captured_exchanges": len(self.exchanges),
            "skipped_exchanges": workflow.skipped_exchanges,
            "truncated_exchanges": workflow.truncated_exchanges,
            "dropped_exchanges": self.dropped_exchanges,
            "captured_variables": list(workflow.captured_variables),
            "redacted_query_params": list(workflow.redacted_query_params),
            "redactions": [
                "Authorization, Cookie, Set-Cookie and other headers are forwarded to the loopback target but never recorded.",
                query_note,
                "Common secret/token/password fields and credential-like values in JSON bodies are replaced with <redacted>.",
                "Non-JSON request bodies are omitted.",
            ],
            "review_required": True,
        }
        Path(f"{out}.record.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        return metadata


def record_http_session(
    *,
    target_url: str,
    output_path: str | Path,
    listen_host: str = "127.0.0.1",
    listen_port: int = 8080,
    workflow_name: str = "recorded-workflow",
    include_prefixes: Sequence[str] = (),
    exclude_prefixes: Sequence[str] = (),
    ignore_static_assets: bool = True,
    redact_all_query: bool = False,
    max_steps: int = _MAX_SEQUENCE_STEPS,
    upstream_timeout: float = 10.0,
    duration: float | None = None,
    stop_after: int | None = None,
    on_ready: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run a loopback recording proxy until interrupted, duration elapses, or stop_after is reached."""
    if duration is not None and duration <= 0:
        raise ValueError("--duration must be greater than zero")

    config = RecorderConfig(
        target_url=target_url,
        listen_host=listen_host,
        listen_port=listen_port,
        workflow_name=workflow_name,
        include_prefixes=tuple(include_prefixes),
        exclude_prefixes=tuple(exclude_prefixes),
        ignore_static_assets=ignore_static_assets,
        redact_all_query=redact_all_query,
        max_steps=max_steps,
        upstream_timeout=upstream_timeout,
        stop_after=stop_after,
    )
    recorder = LoopbackRecorder(config)
    listen_url = recorder.start()

    previous_sigterm: Any = None
    installed_sigterm = False
    if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGTERM"):
        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            recorder.stop_event.set()

        previous_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _handle_sigterm)
        installed_sigterm = True

    try:
        if on_ready is not None:
            on_ready(listen_url)
        else:
            print(
                f"Recording loopback traffic on {listen_url} -> {recorder.target_url} "
                "(press Ctrl+C to stop and save)...",
                file=sys.stderr,
                flush=True,
            )

        deadline = (time.monotonic() + duration) if duration is not None else None
        while not recorder.stop_event.is_set():
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                recorder.stop_event.wait(timeout=min(0.2, remaining))
            else:
                recorder.stop_event.wait(timeout=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        if installed_sigterm:
            signal.signal(signal.SIGTERM, previous_sigterm)
        recorder.stop()

    return recorder.save(output_path, listen_url=listen_url)
