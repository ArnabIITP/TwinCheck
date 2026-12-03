"""Implementation modules for validated stateful HTTP workflows."""
from __future__ import annotations
import hashlib
import json
import re
import time
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import quote, urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, build_opener
from .. import __version__
from ..compare import CompareOptions, _behavior_signature, difference_kinds
from ..contract import CompatibilityContract, OutputContract
from ..http_engine import HttpTarget, _NoRedirectHandler, _read_response, parse_request_headers, validate_local_base_url
from ..report import REPORT_SCHEMA_VERSION
from ..runner import Observation
_MAX_SEQUENCE_FILE_BYTES = 5 * 1024 * 1024
_MAX_SEQUENCE_STEPS = 25
_MAX_SEQUENCE_BODY_BYTES = 10 * 1024 * 1024
_MAX_SEQUENCE_REPEAT = 5
_ALLOWED_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TEMPLATE_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}")
_PLACEHOLDER_SENTINEL = "\u0000TWINCHECK_TEMPLATE_"
_SENSITIVE_POINTER_SEGMENT = re.compile(r"(?:pass(?:word)?|secret|token|authorization|cookie|session|credential|api[_-]?key)", re.IGNORECASE)


from .sequence import _resolve_pointer
from .session import _make_session_opener

def _verify_reset_health(
    *,
    health: Mapping[str, Any],
    reference_url: str,
    candidate_url: str,
    timeout: float,
    max_output_bytes: int,
    request_headers: tuple[tuple[str, str], ...],
    response_headers: tuple[str, ...],
) -> dict[str, Any]:
    """Verify state assertions after reset without retaining observed values."""
    failures: list[str] = []
    checks: list[dict[str, Any]] = []
    for side, base_url in (("reference", reference_url), ("candidate", candidate_url)):
        target = HttpTarget(base_url, "GET", health["path"], request_headers, response_headers)
        observation = _read_response(target, None, timeout=timeout, max_output_bytes=max_output_bytes, opener=_make_session_opener())
        envelope: Any = None
        status: int | None = None
        transport_ok = not observation.timed_out and observation.returncode == 0
        if transport_ok:
            try:
                envelope = json.loads(observation.stdout)
                candidate_status = envelope.get("status") if isinstance(envelope, dict) else None
                if type(candidate_status) is int:
                    status = candidate_status
            except (json.JSONDecodeError, RecursionError):
                envelope = None
        side_check: dict[str, Any] = {"side": side, "status": status, "transport_ok": transport_ok, "passed": False, "assertions": []}
        if not transport_ok:
            failures.append(f"{side}: health request transport failed or timed out")
        elif status is None or not 200 <= status < 300:
            failures.append(f"{side}: health endpoint did not return 2xx")
        else:
            assertion_failed = False
            for assertion in health["assertions"]:
                pointer, expected = assertion["pointer"], assertion["equals"]
                try:
                    actual = _resolve_pointer(envelope, pointer)
                    matched = type(actual) is type(expected) and actual == expected
                except ValueError:
                    matched = False
                side_check["assertions"].append({"pointer": pointer, "passed": matched})
                if not matched:
                    assertion_failed = True
                    failures.append(f"{side}: assertion failed at {pointer}")
            side_check["passed"] = not assertion_failed
        checks.append(side_check)
    result = {"verified": not failures, "path": health["path"], "checks": checks}
    if failures:
        raise ValueError("reset health check failed; no tested workflow was sent: " + "; ".join(failures[:8]))
    return result



def _validate_sequence_reset(run: Mapping[str, Any]) -> None:
    """Require every reset step to complete with a successful HTTP status on both targets."""
    side_failures: list[str] = []
    for step in run.get("step_results", []):
        name = step.get("name", "unnamed-reset-step")
        for side in ("reference", "candidate"):
            observation = step.get(side)
            if not isinstance(observation, dict):
                side_failures.append(f"{name} ({side}: no response)")
                continue
            if observation.get("timed_out") or observation.get("returncode") != 0:
                side_failures.append(f"{name} ({side}: transport failure or timeout)")
                continue
            try:
                envelope = json.loads(observation.get("stdout", ""))
                status = envelope.get("status") if isinstance(envelope, dict) else None
            except (json.JSONDecodeError, RecursionError):
                status = None
            if type(status) is not int or not 200 <= status < 300:
                side_failures.append(f"{name} ({side}: reset status was not 2xx)")
        if step.get("errors") or step.get("capture_errors"):
            side_failures.append(f"{name} (reset request rendering or capture failed)")
    if side_failures:
        raise ValueError("reset sequence failed; no exploration request was sent: " + "; ".join(side_failures[:8]))


