#!/usr/bin/env python3
"""Register the deployed AgentOps Cloud Run A2A agent in Gemini Enterprise.

Uses `gcloud auth print-access-token` (or ADC) against the Discovery Engine
`v1alpha` agents endpoint with `a2aAgentDefinition`.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import httpx

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agentops.server import build_a2a_agent_card_dict  # noqa: E402


def _get_access_token() -> str:
    gcloud = shutil.which("gcloud") or str(Path.home() / "google-cloud-sdk/bin/gcloud")
    env = dict(os.environ)
    if Path("/usr/local/bin/python3.13").is_file() and "CLOUDSDK_PYTHON" not in env:
        env["CLOUDSDK_PYTHON"] = "/usr/local/bin/python3.13"
    proc = subprocess.run(
        [gcloud, "auth", "print-access-token"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"Failed to obtain gcloud access token: {proc.stderr.strip()}")
    return proc.stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Register AgentOps A2A agent in Gemini Enterprise.")
    parser.add_argument("--project", required=True, help="GCP project ID (e.g. gemini-enterprise-495207)")
    parser.add_argument("--engine", required=True, help="Gemini Enterprise app/engine ID")
    parser.add_argument("--location", default="global", help="Discovery Engine location (default: global)")
    parser.add_argument("--service-url", required=True, help="Deployed Cloud Run HTTPS URL")
    parser.add_argument("--agent-id", default="agentops-automations", help="Agent ID (optional)")
    parser.add_argument("--display-name", default="AgentOps Automations", help="Display name in Gemini Enterprise")
    args = parser.parse_args() if argv is None else parser.parse_args(argv)

    card = build_a2a_agent_card_dict(args.service_url.rstrip("/"))
    card["name"] = args.display_name
    payload = {
        "displayName": args.display_name,
        "description": card["description"],
        "a2aAgentDefinition": {
            "jsonAgentCard": json.dumps(card, separators=(",", ":")),
        },
        "sharingConfig": {"scope": "ALL_USERS"},
    }

    base = (
        f"https://discoveryengine.googleapis.com/v1alpha/projects/{args.project}"
        f"/locations/{args.location}/collections/default_collection"
        f"/engines/{args.engine}/assistants/default_assistant/agents"
    )
    token = _get_access_token()
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Goog-User-Project": args.project,
        "Content-Type": "application/json",
    }

    # Check if an agent with this displayName already exists and update via PATCH if so.
    existing_name: str | None = None
    list_resp = httpx.get(base, headers=headers, timeout=30)
    if list_resp.status_code == 200:
        for item in list_resp.json().get("agents", []):
            if item.get("displayName") == args.display_name or str(item.get("name", "")).endswith(
                f"/{args.agent_id}"
            ):
                existing_name = item["name"]
                break

    if existing_name:
        patch_url = f"https://discoveryengine.googleapis.com/v1alpha/{existing_name}?updateMask=displayName,description,a2aAgentDefinition,sharingConfig"
        resp = httpx.patch(patch_url, headers=headers, json=payload, timeout=30)
        action = "UPDATED"
    else:
        resp = httpx.post(base, headers=headers, json=payload, timeout=30)
        action = "CREATED"

    if resp.status_code not in (200, 201):
        print(f"ERROR ({resp.status_code}): {resp.text[:1200]}", file=sys.stderr)
        return 1

    data = resp.json()
    print(f"{action}: {data.get('name')}")
    print(f"  displayName: {data.get('displayName')}")
    print(f"  state      : {data.get('state')}")
    print(f"  a2a_url    : {card['url']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
