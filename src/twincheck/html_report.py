"""Offline HTML and GitHub Actions report writers."""
from __future__ import annotations
import copy
import html
import json
import os
from pathlib import Path
from typing import Any

from ._privacy import SENSITIVE_KEY_RE as _SENSITIVE_FIELD_NAME_RE, looks_like_secret_value


def _redact(document: Any, pointer: str) -> None:
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        return
    parts = [item.replace("~1", "/").replace("~0", "~") for item in pointer[1:].split("/")]
    def apply(node: Any, index: int) -> None:
        part = parts[index]
        last = index == len(parts) - 1
        if part == "*":
            if isinstance(node, dict):
                children = list(node.values())
                if last:
                    node.clear()
                else:
                    for child in children:
                        apply(child, index + 1)
            elif isinstance(node, list):
                if last:
                    for child_index in range(len(node)):
                        node[child_index] = "<ignored>"
                else:
                    for child in node:
                        apply(child, index + 1)
            return
        if last:
            if isinstance(node, dict):
                node.pop(part, None)
            elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
                node[int(part)] = "<ignored>"
            return
        if isinstance(node, dict) and part in node:
            apply(node[part], index + 1)
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            apply(node[int(part)], index + 1)
    apply(document, 0)


def _apply_value_rule(document: Any, pointer: str, rule_type: str) -> None:
    """Replace typed contract fields in the masked evidence view."""
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        return
    parts = [item.replace("~1", "/").replace("~0", "~") for item in pointer[1:].split("/")]
    placeholder = "<" + rule_type + ">"
    def apply(node: Any, index: int) -> None:
        part = parts[index]
        last = index == len(parts) - 1
        if part == "*":
            if isinstance(node, dict):
                for key in list(node):
                    if last:
                        node[key] = placeholder
                    else:
                        apply(node[key], index + 1)
            elif isinstance(node, list):
                for item_index in range(len(node)):
                    if last:
                        node[item_index] = placeholder
                    else:
                        apply(node[item_index], index + 1)
            return
        if isinstance(node, dict) and part in node:
            if last:
                node[part] = placeholder
            else:
                apply(node[part], index + 1)
        elif isinstance(node, list) and part.isascii() and part.isdigit() and int(part) < len(node):
            item_index = int(part)
            if last:
                node[item_index] = placeholder
            else:
                apply(node[item_index], index + 1)
    apply(document, 0)



def _redact_sensitive_fields(value: Any) -> None:
    """Mask common secret-bearing JSON keys and recognized secret values in the masked report."""
    if isinstance(value, dict):
        for key, item in list(value.items()):
            if _SENSITIVE_FIELD_NAME_RE.search(str(key)):
                value[key] = "<redacted>"
            elif isinstance(item, str) and looks_like_secret_value(item):
                value[key] = "<redacted>"
            else:
                _redact_sensitive_fields(item)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            if isinstance(item, str) and looks_like_secret_value(item):
                value[index] = "<redacted>"
            else:
                _redact_sensitive_fields(item)


def _masked(report: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(report)
    contract = result.get("compatibility_contract", {})
    paths: list[str] = []
    value_rules: list[tuple[str, str]] = []
    if isinstance(contract, dict):
        for field in ("stdout", "stderr"):
            rule = contract.get(field, {})
            if isinstance(rule, dict) and rule.get("mode") == "json":
                paths.extend(p for p in rule.get("ignore_paths", []) if isinstance(p, str))
                raw_rules = rule.get("value_rules", {})
                if isinstance(raw_rules, dict):
                    for pointer, definition in raw_rules.items():
                        rule_type = definition.get("type") if isinstance(definition, dict) else definition
                        if isinstance(pointer, str) and isinstance(rule_type, str):
                            value_rules.append((pointer, rule_type))
    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in list(value.items()):
                if _SENSITIVE_FIELD_NAME_RE.search(str(key)):
                    value[key] = "<redacted>"
                elif key in ("stdout", "stderr") and isinstance(item, str):
                    try:
                        parsed = json.loads(item)
                    except (json.JSONDecodeError, RecursionError):
                        continue
                    for path in paths:
                        _redact(parsed, path)
                    for pointer, rule_type in value_rules:
                        _apply_value_rule(parsed, pointer, rule_type)
                    _redact_sensitive_fields(parsed)
                    value[key] = json.dumps(parsed, sort_keys=True, ensure_ascii=False)
                elif key == "input" and isinstance(item, str):
                    # CLI inputs are retained as strings in evidence reports. When an
                    # input is JSON, mask sensitive-key values in the safe view too.
                    try:
                        parsed = json.loads(item)
                    except (json.JSONDecodeError, RecursionError):
                        continue
                    if isinstance(parsed, (dict, list)):
                        _redact_sensitive_fields(parsed)
                        value[key] = json.dumps(parsed, sort_keys=True, ensure_ascii=False)
                else:
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
    walk(result)
    return result


def _timeline(report: dict[str, Any]) -> str:
    rows: list[str] = []
    for finding in report.get("findings", []):
        for step in finding.get("step_results", []):
            name = html.escape(str(step.get("name", "step")))
            diffs = html.escape(", ".join(str(x) for x in step.get("differences", [])))
            method = html.escape(str(step.get("method", "")))
            path = html.escape(str(step.get("path_template", step.get("path", ""))))
            rows.append("<tr><td>" + name + "</td><td>" + method + " " + path + "</td><td>" + diffs + "</td></tr>")
    if not rows:
        return "<p>No per-step timeline is present in this report.</p>"
    return "<table><thead><tr><th>Step</th><th>Request</th><th>Differences</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>"


def write_html_report(path: str | Path, report: dict[str, Any]) -> None:
    """Write a self-contained HTML report; no external assets or network requests."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    raw = html.escape(json.dumps(report, ensure_ascii=False, indent=2))
    masked = html.escape(json.dumps(_masked(report), ensure_ascii=False, indent=2))
    summary = report.get("summary", {})
    findings = report.get("findings", [])
    verdict = "Differences detected" if findings else "No differences observed"
    seed = report.get("seed", report.get("demo", {}).get("seed", "not recorded"))
    contract_hash = report.get("compatibility_contract_sha256", "not recorded")
    content = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>TwinCheck evidence report</title><style>"
        "body{max-width:1000px;margin:2rem auto;padding:0 1rem;font:16px system-ui;line-height:1.5}"
        "section{border:1px solid #8888;border-radius:12px;padding:1rem;margin:1rem 0}"
        "pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:60vh;overflow:auto}"
        "table{width:100%;border-collapse:collapse}td,th{text-align:left;padding:.5rem;border-bottom:1px solid #8885}"
        "small{color:gray}</style></head><body>"
        "<header><small>TWINCHECK OFFLINE EVIDENCE</small><h1>" + html.escape(verdict) + "</h1>"
        "<p>Differences: <b>" + str(summary.get("differences_found", len(findings))) + "</b>"
        " · Cases/workflows: <b>" + str(report.get("cases_executed", len(report.get("executions", [])))) + "</b>"
        " · Elapsed: <b>" + html.escape(str(report.get("elapsed_seconds", 0))) + "s</b>"
        " · Seed: <b>" + html.escape(str(seed)) + "</b></p>"
        "<small>Contract SHA-256: " + html.escape(str(contract_hash)) + "</small></header>"
        "<section><h2>Execution timeline</h2>" + _timeline(report) + "</section>"
        "<section><h2>Evidence</h2>"
        "<p><button type='button' id='masked-toggle' aria-pressed='true'>Contract-masked view</button> "
        "<button type='button' id='raw-toggle' aria-pressed='false'>Raw observations</button></p>"
        "<pre id='masked-view'>" + masked + "</pre>"
        "<pre id='raw-view' hidden>" + raw + "</pre></section>"
        "<script>"
        "const maskedView=document.getElementById('masked-view');"
        "const rawView=document.getElementById('raw-view');"
        "const maskedButton=document.getElementById('masked-toggle');"
        "const rawButton=document.getElementById('raw-toggle');"
        "function showEvidence(raw){maskedView.hidden=raw;rawView.hidden=!raw;"
        "maskedButton.setAttribute('aria-pressed',String(!raw));"
        "rawButton.setAttribute('aria-pressed',String(raw));}"
        "maskedButton.addEventListener('click',()=>showEvidence(false));"
        "rawButton.addEventListener('click',()=>showEvidence(true));"
        "</script>"
        "<section><h2>Interpretation</h2><p>A clean result covers only the cases executed and is not proof of equivalence. "
        "TwinCheck executes configured targets with the caller's permissions and is not a sandbox.</p></section>"
        "</body></html>"
    )
    destination.write_text(content, encoding="utf-8")


def write_github_summary(report: dict[str, Any], path: str | Path | None = None) -> Path:
    """Append a concise Markdown summary to GITHUB_STEP_SUMMARY."""
    target = str(path) if path is not None else os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        raise ValueError("--github-summary requires GITHUB_STEP_SUMMARY to be set")
    destination = Path(target)
    destination.parent.mkdir(parents=True, exist_ok=True)
    findings = report.get("findings", [])
    verdict = "Differences detected" if findings else "No differences observed"
    lines = [
        "## TwinCheck result", "", "**" + verdict + "**", "",
        "- Cases/workflows executed: " + str(report.get("cases_executed", len(report.get("executions", [])))),
        "- Differences: " + str(report.get("summary", {}).get("differences_found", len(findings))),
        "- Elapsed: " + str(report.get("elapsed_seconds", 0)) + " seconds",
        "- Contract SHA-256: " + str(report.get("compatibility_contract_sha256", "not recorded")),
    ]
    for index, finding in enumerate(findings[:10], start=1):
        categories = ", ".join(str(value) for value in finding.get("differences", []))
        lines.append("- Finding " + str(index) + ": " + (categories or "behavioral difference"))
    with destination.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n\n")
    return destination
