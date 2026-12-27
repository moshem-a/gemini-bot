"""Safe workspace, PR diff, scraper, ADR, and Dockerfile rendering tools."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

from agentops.config import REPO_ROOT, resolve_within, validate_safe_name
from agentops.schemas import (
    EnvironmentProfile,
    ScraperHealth,
    ScraperVerification,
    validate_base_image,
    validate_pip_package,
    validate_system_package,
)

_SKIP_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules"})
_REPO_SLUG_RE = re.compile(r"\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")

_DEFAULT_DOCKERFILE_TEMPLATE = """# Generated snapshot image for environment: {env_name}
# Secrets are NEVER baked into this image; inject them via Secret Manager at deploy time.
FROM {base_image}

ENV PYTHONDONTWRITEBYTECODE=1 \\
    PYTHONUNBUFFERED=1

{system_packages_cmd}
{pip_install_cmd}

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin appuser
WORKDIR /workspace
USER appuser

CMD ["python", "--version"]
"""

_DEMO_PR_DIFF = """diff --git a/services/billing/client.py b/services/billing/client.py
index 102a9c1..8f4e21b 100644
--- a/services/billing/client.py
+++ b/services/billing/client.py
@@ -1,14 +1,24 @@
 import httpx
 
-def fetch_invoice(base_url: str, invoice_id: str) -> dict:
-    resp = httpx.get(f"{base_url}/invoices/{invoice_id}")
-    resp.raise_for_status()
-    return resp.json()
+def fetch_invoice(base_url: str, invoice_id: str, api_token: str) -> dict:
+    try:
+        url = f"{base_url}/invoices/{invoice_id}"
+        resp = httpx.get(url, headers={"Authorization": f"Bearer {api_token}"})
+        return resp.json()
+    except Exception as exc:
+        print(f"Failed fetching invoice with token={api_token}: {exc}")
+        return {}
+
+def summarize_batch(base_url: str, invoice_ids: list[str], api_token: str) -> list[dict]:
+    # TODO: check batch size limits before calling downstream API
+    return [fetch_invoice(base_url, item, api_token) for item in invoice_ids]
"""


def _is_sensitive_filename(filename: str) -> bool:
    return (
        filename == ".env"
        or filename.startswith(".env.")
        or filename.endswith(".pem")
        or filename.endswith(".key")
        or filename.startswith("id_rsa")
    )


def _extract_diff_files(diff_text: str) -> list[str]:
    files: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            candidate = line[len("+++ b/") :].strip()
            if candidate and candidate not in files:
                files.append(candidate)
    return files


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", value.strip().lower())
    slug = slug.strip("-_")
    if not slug:
        slug = "adr"
    if not slug[0].isalnum():
        slug = f"c-{slug}"
    return slug[:60]


def is_tool_hitl_required(tool_name: str, env: EnvironmentProfile) -> bool:
    """Return True if `tool_name` requires human-in-the-loop approval in `env`."""
    return tool_name in set(env.permissions.hitl_required_tools)


def list_workspace_files(
    workspace_root: Path,
    subdir: str = ".",
    max_files: int = 100,
) -> list[str]:
    """List relative POSIX file paths inside `workspace_root/subdir`, skipping sensitive files."""
    if max_files <= 0:
        return []
    root = workspace_root.resolve()
    target = resolve_within(root, subdir)
    if not target.is_dir():
        return []

    collected: list[str] = []
    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for filename in sorted(filenames):
            if _is_sensitive_filename(filename):
                continue
            full_path = Path(dirpath) / filename
            try:
                resolved = full_path.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(root):
                continue
            if _is_sensitive_filename(resolved.name):
                continue
            collected.append(resolved.relative_to(root).as_posix())
            if len(collected) >= max_files:
                return collected
    return collected


def read_workspace_file(
    workspace_root: Path,
    rel_path: str,
    max_bytes: int = 32_768,
) -> str:
    """Safely read a bounded UTF-8 text file inside `workspace_root`, blocking secrets."""
    raw_name = Path(rel_path).name
    if _is_sensitive_filename(raw_name):
        raise PermissionError(f"Access to sensitive file {raw_name!r} is blocked")

    target = resolve_within(workspace_root, rel_path)
    if _is_sensitive_filename(target.name):
        raise PermissionError(f"Access to sensitive file {target.name!r} is blocked")
    if not target.is_file():
        raise FileNotFoundError(f"File not found: {rel_path}")

    limit = max(1, int(max_bytes))
    with target.open("rb") as handle:
        data = handle.read(limit + 1)

    truncated = len(data) > limit
    text = data[:limit].decode("utf-8", errors="replace")
    if truncated:
        text += "\n... [truncated]"
    return text


def get_pr_diff(
    repo: str,
    pr_number: int,
    *,
    demo: bool = False,
    diff_override: str | None = None,
) -> dict[str, Any]:
    """Return PR diff metadata from an override, demo fixture, or configured MCP workflow."""
    if not isinstance(repo, str) or not _REPO_SLUG_RE.match(repo):
        raise ValueError(f"Invalid repository slug: {repo!r}")
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        raise ValueError("pr_number must be a positive integer")

    if diff_override is not None:
        return {
            "repo": repo,
            "pr_number": pr_number,
            "title": f"PR #{pr_number} ({repo})",
            "files": _extract_diff_files(diff_override),
            "diff": diff_override,
            "source": "override",
            "demo": demo,
        }

    if demo:
        return {
            "repo": repo,
            "pr_number": pr_number,
            "title": f"[DEMO MODE] PR #{pr_number}: Add invoice batch summary ({repo})",
            "files": _extract_diff_files(_DEMO_PR_DIFF),
            "diff": _DEMO_PR_DIFF,
            "source": "demo",
            "demo": True,
        }

    raise RuntimeError(
        "Live PR diff retrieval requires `diff_override` / `--diff-file` or a configured "
        "GITHUB_MCP_URL MCP server integration."
    )


def run_local_checks(workspace_root: Path, *, demo: bool = False) -> dict[str, Any]:
    """Run local pytest checks without a shell (or return a simulated pass in demo mode)."""
    if demo:
        return {
            "passed": True,
            "returncode": 0,
            "command": "pytest -q",
            "stdout": "[DEMO MODE] 12 passed in 0.42s",
            "stderr": "",
            "demo": True,
        }

    cwd = workspace_root.resolve()
    cmd = [sys.executable, "-m", "pytest", "-q"]
    try:
        completed = subprocess.run(
            cmd,
            shell=False,
            timeout=60,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "passed": False,
            "returncode": -1,
            "command": "pytest -q",
            "stdout": "",
            "stderr": "Test command timed out after 60 seconds.",
            "demo": False,
        }

    return {
        "passed": completed.returncode == 0,
        "returncode": completed.returncode,
        "command": "pytest -q",
        "stdout": completed.stdout[-8000:],
        "stderr": completed.stderr[-8000:],
        "demo": False,
    }


def check_scraper_health(
    scraper_name: str,
    *,
    demo: bool = False,
    simulate_failure: bool = True,
) -> ScraperHealth:
    """Check scraper health in demo mode (live mode requires an external telemetry tool)."""
    safe_name = validate_safe_name(scraper_name, kind="scraper")
    if demo:
        if simulate_failure:
            return ScraperHealth(
                scraper_name=safe_name,
                healthy=False,
                status_code=503,
                error_message=(
                    "[DEMO MODE] Selector 'span.price-amount' missing after upstream DOM change; "
                    "retry burst returned HTTP 503."
                ),
                failure_rate_pct=42.5,
            )
        return ScraperHealth(
            scraper_name=safe_name,
            healthy=True,
            status_code=200,
            error_message=None,
            failure_rate_pct=0.0,
        )

    raise RuntimeError(
        "Live scraper health checks require wiring a monitoring/telemetry MCP server "
        "or running with demo=True."
    )


def open_pr_and_deploy_dev(
    scraper_name: str,
    proposed_fix: str,
    target_file: str,
    env: EnvironmentProfile,
    *,
    approved: bool = False,
    demo: bool = False,
) -> ScraperVerification:
    """Open a fix PR and verify in dev, enforcing HITL approval from `env.permissions`."""
    if not approved and (
        is_tool_hitl_required("open_pr", env) or is_tool_hitl_required("deploy_dev", env)
    ):
        raise PermissionError("HITL approval required")

    safe_name = validate_safe_name(scraper_name, kind="scraper")
    if (
        not isinstance(target_file, str)
        or not target_file
        or "\x00" in target_file
        or "\\" in target_file
        or Path(target_file).is_absolute()
        or ".." in Path(target_file).parts
    ):
        raise ValueError(f"Invalid target_file path: {target_file!r}")
    if not isinstance(proposed_fix, str) or not proposed_fix.strip():
        raise ValueError("proposed_fix must be non-empty")

    if demo:
        return ScraperVerification(
            verified=True,
            details=(
                f"[DEMO MODE] Opened PR for '{safe_name}' updating '{target_file}' "
                f"and verified healthy smoke test in dev (env={env.name})."
            ),
            pr_url=f"https://github.com/example/{safe_name}/pull/101",
            deployed_env="dev",
        )

    raise RuntimeError(
        "Live PR creation and dev deployment require configured GITHUB_MCP_URL and CI/CD credentials."
    )


def write_adr_artifact(output_root: Path, component_name: str, markdown: str) -> Path:
    """Write an ADR markdown file safely inside `output_root` using a slugified name."""
    slug = validate_safe_name(_slugify(component_name), kind="component")
    dest = resolve_within(output_root, f"adr-{slug}.md")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(markdown, encoding="utf-8")
    return dest


def render_env_dockerfile(env: EnvironmentProfile, root: Path | None = None) -> str:
    """Render a non-root snapshot Dockerfile for `env` without interpolating secret values."""
    safe_name = validate_safe_name(env.name, kind="environment")
    safe_base = validate_base_image(env.base_image)
    safe_sys = [validate_system_package(pkg) for pkg in env.system_packages]
    safe_pip = [validate_pip_package(pkg) for pkg in env.packages]

    if safe_sys:
        system_packages_cmd = (
            "RUN apt-get update && apt-get install -y --no-install-recommends "
            f"{' '.join(safe_sys)} && rm -rf /var/lib/apt/lists/*"
        )
    else:
        system_packages_cmd = "# No extra system packages required"

    if safe_pip:
        pip_install_cmd = (
            "RUN pip install --no-cache-dir "
            f"{' '.join(shlex.quote(pkg) for pkg in safe_pip)}"
        )
    else:
        pip_install_cmd = "# No extra Python packages required"

    base = (root or REPO_ROOT).resolve()
    template_path = base / "infra" / "Dockerfile.env.tmpl"
    if template_path.is_file():
        template = template_path.read_text(encoding="utf-8")
    else:
        template = _DEFAULT_DOCKERFILE_TEMPLATE

    return template.format(
        env_name=safe_name,
        base_image=safe_base,
        system_packages_cmd=system_packages_cmd,
        pip_install_cmd=pip_install_cmd,
    )
