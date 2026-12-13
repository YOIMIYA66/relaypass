"""MCP resources for persisted relaypass jobs, flow checkpoints, and audit reports."""

from __future__ import annotations

import json
from typing import Any

from .core import RelayError
from .flows_admin import list_flows, show_flow
from .report import generate_job_report
from .store import JOB_ID_RE, JobStore

_JOB_URI_PREFIX = "relaypass://job/"
_FLOW_URI_PREFIX = "relaypass://flow/"
_REPORT_SUFFIX = "/report"


def _parse_resource_uri(uri: str) -> tuple[str, bool]:
    expected = "relaypass://job/<job_id> or relaypass://job/<job_id>/report"
    if not uri.startswith(_JOB_URI_PREFIX):
        raise RelayError("invalid_args", f"Invalid resource URI {uri!r}; expected {expected}")
    resource_path = uri[len(_JOB_URI_PREFIX):]
    is_report = resource_path.endswith(_REPORT_SUFFIX)
    job_id = resource_path[:-len(_REPORT_SUFFIX)] if is_report else resource_path
    if not JOB_ID_RE.fullmatch(job_id):
        raise RelayError("invalid_args", f"Invalid resource URI {uri!r}; expected {expected}")
    return job_id, is_report


def list_resource_templates() -> list[dict[str, str]]:
    return [
        {
            "uriTemplate": "relaypass://job/{job_id}",
            "name": "job",
            "description": "Persisted relaypass job JSON record",
            "mimeType": "application/json",
        },
        {
            "uriTemplate": "relaypass://job/{job_id}/report",
            "name": "job_report",
            "description": "Standalone Markdown audit report for a persisted job",
            "mimeType": "text/markdown",
        },
        {
            "uriTemplate": "relaypass://flow/{flow_id}",
            "name": "flow",
            "description": "Persisted relaypass flow checkpoint JSON with resume hint",
            "mimeType": "application/json",
        },
    ]


def list_job_resources(store: JobStore) -> list[dict[str, str]]:
    resources = []
    for job in store.list_jobs(limit=50):
        job_id = job.get("job_id")
        if isinstance(job_id, str) and JOB_ID_RE.fullmatch(job_id):
            resources.append({
                "uri": f"{_JOB_URI_PREFIX}{job_id}",
                "name": job_id,
                "mimeType": "application/json",
            })
    for flow in list_flows(store, limit=25)["flows"]:
        flow_id = flow.get("flow_id")
        if isinstance(flow_id, str) and JOB_ID_RE.fullmatch(flow_id):
            resources.append({
                "uri": f"{_FLOW_URI_PREFIX}{flow_id}",
                "name": f"flow:{flow_id}",
                "mimeType": "application/json",
            })
    return resources


def read_job_resource(store: JobStore, uri: str) -> dict[str, Any]:
    if uri.startswith(_FLOW_URI_PREFIX):
        flow_id = uri[len(_FLOW_URI_PREFIX):]
        if not JOB_ID_RE.fullmatch(flow_id):
            raise RelayError(
                "invalid_args",
                f"Invalid resource URI {uri!r}; expected relaypass://flow/<flow_id>",
            )
        payload = show_flow(store, flow_id)
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": text}]}
    job_id, is_report = _parse_resource_uri(uri)
    try:
        if is_report:
            report = generate_job_report(store, job_id, fmt="markdown", output_path=None)
            return {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": report["content"]}]}
        job = store.load_job(job_id)
    except ValueError as exc:
        raise RelayError("corrupt_job", f"Job {job_id!r} data is corrupt: {exc}") from exc
    text = json.dumps(job, ensure_ascii=False, indent=2)
    return {"contents": [{"uri": uri, "mimeType": "application/json", "text": text}]}
