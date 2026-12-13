"""SARIF 2.1.0 audit report rendering for persisted relaypass jobs."""

from __future__ import annotations

import json
import posixpath
import re
from typing import Any

from . import __version__

SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"
SARIF_VERSION = "2.1.0"
TOOL_URI = "https://github.com/YOIMIYA66/relaypass"
RULES: tuple[dict[str, Any], ...] = (
    {
        "id": "RLP001",
        "name": "gate-violation",
        "shortDescription": {"text": "Mechanical scope, git-metadata, diff-limit, or secret-scan gate violation."},
        "defaultConfiguration": {"level": "error"},
    },
    {
        "id": "RLP002",
        "name": "verify-failed",
        "shortDescription": {"text": "Local verification command returned non-zero exit code or timed out."},
        "defaultConfiguration": {"level": "error"},
    },
    {
        "id": "RLP003",
        "name": "review-finding",
        "shortDescription": {"text": "Independent reviewer finding."},
        "defaultConfiguration": {"level": "warning"},
    },
    {
        "id": "RLP004",
        "name": "job-error",
        "shortDescription": {"text": "Terminal execution error recorded on job."},
        "defaultConfiguration": {"level": "error"},
    },
)
_FAILED_STATES = frozenset({"failed", "errored", "error", "gate_failed", "verify_failed", "blocked", "budget_exceeded"})
_FAILED_VERDICTS = frozenset({"CHANGES_REQUESTED", "FAIL", "BLOCKED"})
_VIOLATION_PATH_RES = (
    re.compile(r"Modified path outside --allow whitelist: (?P<path>.+)$"),
    re.compile(r"Modified forbidden path: (?P<path>.+)$"),
    re.compile(r"Protected audit log changed during run: (?P<path>.+?)(?: \(.*\))?$"),
    re.compile(r"Potential secret detected \([^)]*\)(?: in added line)?: (?P<path>.+)$"),
)
_PATH_LINE_RE = re.compile(r"(?P<path>[^\s:]*[^\s:/\\]+\.[A-Za-z0-9]{1,8}):(?P<line>\d+)(?!\d)")
_FINDING_RE = re.compile(
    r"^\s*(?:[-*+]\s+)?(?:\*\*)?\s*(?P<severity>P[0-3]|BLOCKER|HIGH|MEDIUM|LOW|INFO)(?=[:\s])[:\s]*(?P<body>.*?)\s*$",
    re.IGNORECASE,
)
_SEVERITY_LEVELS: tuple[tuple[frozenset[str], str], ...] = (
    (frozenset({"P0", "P1", "BLOCKER", "HIGH"}), "error"),
    (frozenset({"P2", "MEDIUM"}), "warning"),
    (frozenset({"P3", "LOW", "INFO"}), "note"),
)
MAX_STREAM_CHARS = 600


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _clip(value: Any, limit: int = MAX_STREAM_CHARS) -> str:
    text = _text(value).strip()
    return text if len(text) <= limit else f"{text[:limit]}... [truncated at {limit} characters]"


def _absolute_posix(path: str) -> str:
    # Drop Windows drive letters and UNC roots so no absolute host path can survive normalization.
    return posixpath.normpath("/" + re.sub(r"^[A-Za-z]:", "", path.strip().replace("\\", "/")).lstrip("/"))


def _normalize_uri(path: str, cwd: str) -> str:
    """Return a relative POSIX URI with any absolute `cwd` prefix stripped."""
    text = _absolute_posix(path)
    prefix = _absolute_posix(cwd) if cwd.strip() else ""
    if prefix != "/" and text.lower().startswith(f"{prefix.lower()}/"):
        text = text[len(prefix):]
    return text.lstrip("/")


def _location(path: str, cwd: str, line: int | None = None) -> dict[str, Any]:
    physical: dict[str, Any] = {"artifactLocation": {"uri": _normalize_uri(path, cwd)}}
    if line is not None and line > 0:
        physical["region"] = {"startLine": line}
    return {"physicalLocation": physical}


def _violation_location(violation: str, cwd: str) -> list[dict[str, Any]]:
    for pattern in _VIOLATION_PATH_RES:
        match = pattern.search(violation)
        if match is None:
            continue
        target = match.group("path").strip()
        path_line = re.match(r"^(?P<path>.+):(?P<line>\d+)$", target)
        if path_line:
            return [_location(path_line.group("path"), cwd, int(path_line.group("line")))]
        return [_location(target, cwd)]
    return []


def _with_locations(result: dict[str, Any], locations: list[dict[str, Any]]) -> dict[str, Any]:
    # SARIF requires at least one location when the "locations" property is present.
    if locations:
        result["locations"] = locations
    return result


def _gate_results(data: dict[str, Any]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for view in data["rounds"]:
        for violation in view["gate_violations"]:
            results.append(_with_locations({
                "ruleId": "RLP001",
                "level": "error",
                "message": {"text": f"Round {view['index']} gate violation: {violation}"},
            }, _violation_location(violation, data["cwd"])))
    return results


def _verify_results(data: dict[str, Any]) -> list[dict[str, Any]]:
    if not data["verify"]:
        return []
    results: list[dict[str, Any]] = []
    for item in data["verify"]["results"]:
        if item["passed"]:
            continue
        command = item["cmd"] or "(command)"
        outcome = "timed out" if item["timed_out"] else f"exit {item['returncode']}"
        results.append({
            "ruleId": "RLP002",
            "level": "error",
            "message": {"text": f"Verification command {outcome}: {command}"},
            "properties": {
                "command": item["cmd"],
                "exit_code": item["returncode"],
                "timed_out": item["timed_out"],
                "duration_ms": item["duration_ms"],
                "stdout": _clip(item["stdout"]),
                "stderr": _clip(item["stderr"]),
            },
        })
    return results


def _severity_level(severity: str) -> str:
    for names, level in _SEVERITY_LEVELS:
        if severity.upper() in names:
            return level
    return "warning"


def _finding_result(line: str, cwd: str) -> dict[str, Any] | None:
    match = _FINDING_RE.match(line)
    if match is None:
        return None
    severity, body = match.group("severity"), match.group("body")
    location = _PATH_LINE_RE.search(body)
    return _with_locations({
        "ruleId": "RLP003",
        "level": _severity_level(severity),
        "message": {"text": line.strip().lstrip("-*+ ").strip() or line.strip()},
    }, [_location(location.group("path"), cwd, int(location.group("line")))] if location else [])


def _review_results(data: dict[str, Any]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for review in data["reviews"]:
        findings = [
            finding
            for finding in (_finding_result(line, data["cwd"]) for line in review["findings"].splitlines())
            if finding is not None
        ]
        if findings:
            results.extend(findings)
        elif review["verdict"].upper() in _FAILED_VERDICTS:
            summary = f"Round {review['round_index']} review verdict {review['verdict']}"
            if review["summary"]:
                summary += f": {review['summary']}"
            results.append({"ruleId": "RLP003", "level": "warning", "message": {"text": _clip(summary)}})
    return results


def _error_result(data: dict[str, Any]) -> list[dict[str, Any]]:
    error = data["last_error"]
    if not error or error["code"] == "gate_failed":
        return []
    return [{
        "ruleId": "RLP004",
        "level": "error",
        "message": {"text": _clip(f"{error['code']}: {error['message']}")},
        "properties": {"phase": error["phase"]},
    }]


def render_sarif_report(data: dict[str, Any]) -> str:
    """Render collected job data as a SARIF 2.1.0 JSON string."""
    results = [*_gate_results(data), *_verify_results(data), *_review_results(data), *_error_result(data)]
    run = {
        "tool": {
            "driver": {
                "name": "relaypass",
                "version": __version__,
                "informationUri": TOOL_URI,
                "rules": [dict(rule) for rule in RULES],
            }
        },
        "invocations": [{
            "executionSuccessful": data["state"] not in _FAILED_STATES,
            "properties": {
                "job_id": data["job_id"],
                "state": data["state"],
                "backend": data["backend"],
                "model": data["model"],
                "rounds_count": len(data["rounds"]),
                "duration_ms": data["duration_ms"],
                "credits": data["credits"],
                "cost_usd": data["cost_usd"],
            },
        }],
        "results": results,
    }
    return json.dumps(
        {"$schema": SARIF_SCHEMA, "version": SARIF_VERSION, "runs": [run]}, indent=2, ensure_ascii=False
    ) + "\n"
