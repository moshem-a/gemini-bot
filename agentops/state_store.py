"""Optional zero-dependency GCS state persistence and local bot memory helpers.

When ``AGENTOPS_STATE_BUCKET`` is unset (local dev and unit tests), all GCS sync
operations are fast no-ops with zero network calls. When configured on Cloud Run,
uses Application Default Credentials (``google.auth``) and ``httpx`` against the
Google Cloud Storage JSON API to survive scale-to-zero restarts.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import threading
from typing import Any
from urllib.parse import quote

import httpx

from agentops.config import REPO_ROOT, get_settings, resolve_within, validate_safe_name
from agentops.cost import log_json

_GCS_API_BASE = "https://storage.googleapis.com"
_GCS_SCOPE = "https://www.googleapis.com/auth/devstorage.read_write"
_STATE_PREFIX = "agentops-state/"
_HYDRATED_DIRS = ("bots", "environments", "fleets", "outputs/memory")
_MAX_MEMORY_BYTES = 131_072
_MEMORY_TAIL_CHARS = 6_000

_sync_lock = threading.Lock()


def _get_access_token() -> str:
    import google.auth
    import google.auth.transport.requests

    creds, _ = google.auth.default(scopes=[_GCS_SCOPE])
    if not creds.valid or not creds.token:
        creds.refresh(google.auth.transport.requests.Request())
    if not creds.token:
        raise RuntimeError("Unable to obtain ADC access token for GCS state store")
    return str(creds.token)


def _object_name(rel_key: str) -> str:
    clean = rel_key.replace("\\", "/").lstrip("/")
    if not clean or ".." in clean.split("/") or "\x00" in clean:
        raise ValueError(f"Invalid state object key: {rel_key!r}")
    return f"{_STATE_PREFIX}{clean}"


def sync_file_up(
    local_path: Path,
    rel_key: str,
    *,
    bucket: str | None = None,
    transport: httpx.BaseTransport | None = None,
    token: str | None = None,
) -> bool:
    """Best-effort upload of `local_path` to `gs://<bucket>/agentops-state/<rel_key>`."""
    target_bucket = (bucket if bucket is not None else get_settings().state_bucket) or ""
    if not target_bucket or not local_path.is_file():
        return False
    obj = _object_name(rel_key)
    try:
        access_token = token if token is not None else _get_access_token()
        data = local_path.read_bytes()
        url = f"{_GCS_API_BASE}/upload/storage/v1/b/{quote(target_bucket, safe='')}/o"
        with _sync_lock, httpx.Client(timeout=15.0, transport=transport) as client:
            resp = client.post(
                url,
                params={"uploadType": "media", "name": obj},
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/octet-stream",
                },
                content=data,
            )
            resp.raise_for_status()
        return True
    except Exception as exc:
        log_json(
            "WARNING",
            "state_store.sync_up_failed",
            bucket=target_bucket,
            key=rel_key,
            error_type=type(exc).__name__,
        )
        return False


def delete_remote_file(
    rel_key: str,
    *,
    bucket: str | None = None,
    transport: httpx.BaseTransport | None = None,
    token: str | None = None,
) -> bool:
    """Best-effort delete of `gs://<bucket>/agentops-state/<rel_key>`."""
    target_bucket = (bucket if bucket is not None else get_settings().state_bucket) or ""
    if not target_bucket:
        return False
    obj = _object_name(rel_key)
    try:
        access_token = token if token is not None else _get_access_token()
        url = f"{_GCS_API_BASE}/storage/v1/b/{quote(target_bucket, safe='')}/o/{quote(obj, safe='')}"
        with _sync_lock, httpx.Client(timeout=15.0, transport=transport) as client:
            resp = client.delete(url, headers={"Authorization": f"Bearer {access_token}"})
            if resp.status_code not in (200, 204, 404):
                resp.raise_for_status()
        return True
    except Exception as exc:
        log_json(
            "WARNING",
            "state_store.delete_failed",
            bucket=target_bucket,
            key=rel_key,
            error_type=type(exc).__name__,
        )
        return False


def hydrate_state(
    root: Path | None = None,
    *,
    runs_log_path: Path | None = None,
    bucket: str | None = None,
    transport: httpx.BaseTransport | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """Download persisted bots, environments, fleets, memory, and runs.jsonl from GCS."""
    cfg = get_settings()
    target_bucket = (bucket if bucket is not None else cfg.state_bucket) or ""
    if not target_bucket:
        return {"enabled": False, "downloaded": 0}
    base = (root or REPO_ROOT).resolve()
    target_runs = runs_log_path if runs_log_path is not None else cfg.runs_log_path
    downloaded = 0
    try:
        access_token = token if token is not None else _get_access_token()
        list_url = f"{_GCS_API_BASE}/storage/v1/b/{quote(target_bucket, safe='')}/o"
        with _sync_lock, httpx.Client(timeout=20.0, transport=transport) as client:
            resp = client.get(
                list_url,
                params={"prefix": _STATE_PREFIX, "maxResults": 500},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            resp.raise_for_status()
            items = resp.json().get("items", []) if isinstance(resp.json(), dict) else []
            for item in items:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "")
                if not name.startswith(_STATE_PREFIX) or name.endswith("/"):
                    continue
                rel = name.removeprefix(_STATE_PREFIX)
                if ".." in rel.split("/") or rel.startswith("/") or "\\" in rel:
                    continue
                if rel == ".agentops/runs.jsonl":
                    dest = Path(target_runs)
                elif any(rel.startswith(f"{prefix}/") for prefix in _HYDRATED_DIRS):
                    dest = resolve_within(base, rel)
                else:
                    continue
                obj_url = f"{_GCS_API_BASE}/storage/v1/b/{quote(target_bucket, safe='')}/o/{quote(name, safe='')}"
                dl = client.get(
                    obj_url,
                    params={"alt": "media"},
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                if dl.status_code == 200:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(dl.content)
                    downloaded += 1
        log_json("INFO", "state_store.hydrated", bucket=target_bucket, downloaded=downloaded)
        return {"enabled": True, "bucket": target_bucket, "downloaded": downloaded}
    except Exception as exc:
        log_json(
            "WARNING",
            "state_store.hydrate_failed",
            bucket=target_bucket,
            error_type=type(exc).__name__,
        )
        return {"enabled": True, "bucket": target_bucket, "downloaded": downloaded, "error": type(exc).__name__}


def local_memory_path(bot_name: str, root: Path | None = None) -> Path:
    """Return the canonical local Markdown memory path for `bot_name`."""
    safe = validate_safe_name(bot_name, kind="bot")
    base = (root or REPO_ROOT).resolve()
    return resolve_within(base, f"outputs/memory/{safe}.md")


def read_local_bot_memory(
    bot_name: str, *, root: Path | None = None, tail_chars: int = _MEMORY_TAIL_CHARS
) -> str:
    """Read the bounded tail of a bot's local conclusion log (empty string if absent)."""
    path = local_memory_path(bot_name, root=root)
    if not path.is_file():
        return ""
    raw = path.read_bytes()[:_MAX_MEMORY_BYTES]
    text = raw.decode("utf-8", errors="replace")
    if len(text) > tail_chars:
        return "...[earlier entries truncated]\n" + text[-tail_chars:]
    return text


def append_local_bot_memory(
    bot_name: str,
    entry_markdown: str,
    *,
    run_id: str,
    root: Path | None = None,
    sync_gcs: bool = True,
) -> Path:
    """Append a timestamped conclusion block to `outputs/memory/<bot_name>.md`."""
    safe = validate_safe_name(bot_name, kind="bot")
    path = local_memory_path(safe, root=root)
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    header = f"# AgentOps Memory Log: `{safe}`\n\n" if not path.is_file() else ""
    block = f"{header}## Run `{run_id}` — {ts}\n\n{entry_markdown.strip()[:6000]}\n\n"
    existing = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    combined = (existing + block)[-_MAX_MEMORY_BYTES:]
    path.write_text(combined, encoding="utf-8")
    if sync_gcs:
        sync_file_up(path, f"outputs/memory/{safe}.md")
    return path
