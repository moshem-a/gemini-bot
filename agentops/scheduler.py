"""Cloud Scheduler job specification builder and optional REST API sync."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote

import httpx

from agentops.config import get_settings, list_bots, load_fleet_manifest

_SCHEDULER_BASE = "https://cloudscheduler.googleapis.com/v1"
_GCP_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_CRON_RE = re.compile(r"\A[^\s]+\s+[^\s]+\s+[^\s]+\s+[^\s]+\s+[^\s]+\Z")


def build_schedule_specs(
    *,
    service_url: str | None = None,
    project: str | None = None,
    location: str | None = None,
    invoker_sa: str | None = None,
    time_zone: str = "UTC",
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """Build deterministic Cloud Scheduler HTTP job specs for scheduled bots and scraper fleets."""
    cfg = get_settings()
    base_url = (service_url or cfg.public_url or "https://YOUR_CLOUD_RUN_URL").rstrip("/")
    proj = (project or cfg.scheduler_project or "YOUR_PROJECT").strip()
    loc = (location or cfg.scheduler_location or "us-central1").strip()
    sa = (invoker_sa or cfg.scheduler_invoker_sa or f"agentops-scheduler@{proj}.iam.gserviceaccount.com").strip()

    specs: list[dict[str, Any]] = []
    for bot in list_bots(root=root):
        cron = (bot.schedule_cron or "").strip()
        if not cron:
            continue
        if not _CRON_RE.match(cron):
            continue
        job_id = f"agentops-bot-{bot.name.replace('_', '-')}"[:63]
        body_obj: dict[str, Any] = {
            "workflow": "bot",
            "bot_name": bot.name,
            "environment": bot.environment,
            "demo": False,
            "approved": False,
            "payload": {"prompt": f"Scheduled run for {bot.name}."},
        }
        specs.append(
            {
                "job_id": job_id,
                "kind": "bot",
                "target": bot.name,
                "schedule": cron,
                "time_zone": time_zone,
                "project": proj,
                "location": loc,
                "uri": f"{base_url}/api/v1/runs",
                "invoker_sa": sa,
                "body": body_obj,
                "resource_name": f"projects/{proj}/locations/{loc}/jobs/{job_id}",
            }
        )

    manifest = load_fleet_manifest(root=root)
    fleet_cron = (manifest.schedule_cron or "").strip()
    if fleet_cron and _CRON_RE.match(fleet_cron) and any(t.enabled for t in manifest.targets):
        job_id = "agentops-scraping-fleet-batch"
        body_obj = {
            "workflow": "scraping_fleet_batch",
            "environment": "dev-scraper",
            "demo": False,
            "approved": False,
            "payload": {"only_enabled": True},
        }
        specs.append(
            {
                "job_id": job_id,
                "kind": "fleet",
                "target": "scrapers",
                "schedule": fleet_cron,
                "time_zone": time_zone,
                "project": proj,
                "location": loc,
                "uri": f"{base_url}/api/v1/runs",
                "invoker_sa": sa,
                "body": body_obj,
                "resource_name": f"projects/{proj}/locations/{loc}/jobs/{job_id}",
            }
        )
    return specs


def _to_cloud_scheduler_payload(spec: dict[str, Any]) -> dict[str, Any]:
    encoded_body = base64.b64encode(
        json.dumps(spec["body"], separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    return {
        "name": spec["resource_name"],
        "description": f"AgentOps scheduled {spec['kind']}: {spec['target']}",
        "schedule": spec["schedule"],
        "timeZone": spec["time_zone"],
        "httpTarget": {
            "uri": spec["uri"],
            "httpMethod": "POST",
            "headers": {"Content-Type": "application/json"},
            "body": encoded_body,
            "oidcToken": {
                "serviceAccountEmail": spec["invoker_sa"],
                "audience": spec["uri"].removesuffix("/api/v1/runs"),
            },
        },
    }


def sync_schedules(
    *,
    apply: bool = False,
    service_url: str | None = None,
    project: str | None = None,
    location: str | None = None,
    invoker_sa: str | None = None,
    root: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """Preview or upsert Cloud Scheduler HTTP jobs via the Cloud Scheduler REST API."""
    specs = build_schedule_specs(
        service_url=service_url,
        project=project,
        location=location,
        invoker_sa=invoker_sa,
        root=root,
    )
    if not apply:
        return {"applied": False, "count": len(specs), "jobs": specs}

    if not specs:
        return {"applied": True, "count": 0, "results": []}

    proj = specs[0]["project"]
    loc = specs[0]["location"]
    if not _GCP_ID_RE.match(proj) or proj == "YOUR_PROJECT":
        raise ValueError("Valid AGENTOPS_SCHEDULER_PROJECT / --project is required to apply schedules")
    if not _GCP_ID_RE.match(loc):
        raise ValueError("Valid AGENTOPS_SCHEDULER_LOCATION / --location is required")

    if token is None:
        import google.auth
        import google.auth.transport.requests

        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds.refresh(google.auth.transport.requests.Request())
        access_token = str(creds.token)
    else:
        access_token = token

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    parent = f"projects/{quote(proj, safe='')}/locations/{quote(loc, safe='')}"
    results: list[dict[str, Any]] = []
    with httpx.Client(timeout=20.0, transport=transport) as client:
        for spec in specs:
            payload = _to_cloud_scheduler_payload(spec)
            job_url = f"{_SCHEDULER_BASE}/{spec['resource_name']}"
            patch_resp = client.patch(job_url, headers=headers, json=payload)
            if patch_resp.status_code in (200, 201):
                results.append({"job_id": spec["job_id"], "action": "updated", "schedule": spec["schedule"]})
            elif patch_resp.status_code == 404:
                create_resp = client.post(f"{_SCHEDULER_BASE}/{parent}/jobs", headers=headers, json=payload)
                create_resp.raise_for_status()
                results.append({"job_id": spec["job_id"], "action": "created", "schedule": spec["schedule"]})
            else:
                patch_resp.raise_for_status()
    return {"applied": True, "count": len(results), "results": results}
