"""Optional SSRF-safe outbound webhook notifications (Slack, Discord, generic HTTPS)."""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlparse

import httpx

from agentops.config import get_settings
from agentops.cost import log_json, redact_sensitive
from agentops.schemas import RunReceipt, validate_secret_key
from agentops.tools import validate_public_url


def build_notification_text(receipt: RunReceipt) -> str:
    """Format a compact, redacted notification message for a completed or paused run."""
    out = receipt.output if isinstance(receipt.output, dict) else {}
    total_tokens = receipt.total_input_tokens + receipt.total_output_tokens
    lines = [
        f"*AgentOps* `{receipt.workflow}` ({receipt.environment}) — *{receipt.status}* [{receipt.mode}]",
        f"Run `{receipt.run_id}` | tokens: {total_tokens:,} | est. cost: ${receipt.total_cost_usd:.6f}",
    ]
    if receipt.hitl_pending_action:
        lines.append(f"Approval required: `{receipt.hitl_pending_action}`")
    for key, label in (("pr_url", "PR"), ("issue_url", "Issue")):
        val = out.get(key)
        if isinstance(val, str) and val.startswith("https://"):
            lines.append(f"{label}: {val}")
    if receipt.error:
        lines.append(f"Error: {str(redact_sensitive(receipt.error))[:240]}")
    return str(redact_sensitive("\n".join(lines)))


def send_run_notification(
    receipt: RunReceipt,
    *,
    webhook_env: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Post a redacted notification to an allow-listed HTTPS webhook (never logs URL)."""
    cfg = get_settings()
    raw_url: str | None = None
    source = "none"
    if webhook_env and webhook_env.strip():
        env_key = validate_secret_key(webhook_env.strip())
        raw_url = os.environ.get(env_key, "").strip() or None
        source = env_key
    elif cfg.notify_webhook_url:
        raw_url = cfg.notify_webhook_url.strip() or None
        source = "AGENTOPS_NOTIFY_WEBHOOK_URL"

    if not raw_url:
        return {"sent": False, "reason": "not_configured"}

    parsed = urlparse(raw_url)
    if parsed.scheme != "https":
        log_json("WARNING", "notify.rejected_scheme", source=source)
        return {"sent": False, "reason": "https_required"}

    try:
        checked_url = validate_public_url(
            raw_url,
            allowed_hosts=cfg.allowed_webhook_hosts,
            allow_loopback=False,
        )
    except ValueError:
        log_json("WARNING", "notify.rejected_host", source=source)
        return {"sent": False, "reason": "host_not_allowed"}

    text = build_notification_text(receipt)
    payload: dict[str, Any] = {
        "text": text,
        "content": text,
        "agentops": {
            "run_id": receipt.run_id,
            "workflow": receipt.workflow,
            "environment": receipt.environment,
            "status": receipt.status,
            "mode": receipt.mode,
            "total_cost_usd": receipt.total_cost_usd,
        },
    }
    try:
        with httpx.Client(timeout=8.0, follow_redirects=False, transport=transport) as client:
            resp = client.post(checked_url, json=payload)
            ok = 200 <= resp.status_code < 300
        if not ok:
            log_json("WARNING", "notify.http_error", source=source, status_code=resp.status_code)
        return {"sent": ok, "status_code": int(resp.status_code), "source": source}
    except Exception as exc:
        log_json("WARNING", "notify.failed", source=source, error_type=type(exc).__name__)
        return {"sent": False, "reason": type(exc).__name__, "source": source}
