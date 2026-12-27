"""Safe workspace, PR diff, scraper, ADR, and Dockerfile rendering tools."""

from __future__ import annotations

import ipaddress
import os
import re
import shlex
import socket
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from agentops.config import REPO_ROOT, get_settings, resolve_within, validate_safe_name
from agentops.github_client import GitHubAPIError, GitHubClient, get_secret_stripped_env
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
    lowered = filename.lower()
    return (
        lowered == ".env"
        or lowered.startswith(".env.")
        or lowered.endswith(".pem")
        or lowered.endswith(".key")
        or lowered.startswith("id_rsa")
    )


def _check_public_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_loopback: bool,
) -> None:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        _check_public_ip(ip_obj.ipv4_mapped, allow_loopback=allow_loopback)
        return
    if ip_obj.is_loopback:
        if allow_loopback:
            return
        raise ValueError(f"Loopback address {ip_obj} is not allowed")
    if (
        ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        raise ValueError(f"Non-public IP address {ip_obj} is not allowed")


def validate_public_url(
    url: str,
    *,
    allowed_hosts: list[str] | None = None,
    allow_loopback: bool = False,
) -> str:
    """Validate an HTTP(S) URL against SSRF targets and the configured host allow-list."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL must be a non-empty string")
    cleaned = url.strip()
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError("URL contains forbidden whitespace or control characters")

    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"URL scheme {parsed.scheme!r} is not allowed; use http or https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Embedded credentials in URL are not allowed")

    hostname = parsed.hostname
    if not hostname:
        raise ValueError("URL must include a hostname")
    host_lower = hostname.lower().rstrip(".")
    if not host_lower:
        raise ValueError("URL must include a hostname")

    if not allow_loopback and host_lower in {"localhost", "localhost.localdomain"}:
        raise ValueError(f"Loopback hostname {host_lower!r} is not allowed")

    is_ip_literal = False
    try:
        ip_obj = ipaddress.ip_address(host_lower)
        is_ip_literal = True
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        _check_public_ip(ip_obj, allow_loopback=allow_loopback)

    if not (allow_loopback and host_lower in {"127.0.0.1", "localhost"}):
        raw_hosts = (
            allowed_hosts
            if allowed_hosts is not None
            else get_settings().allowed_scraper_hosts
        )
        normalized_hosts: list[str] = []
        for entry in raw_hosts:
            item = str(entry).strip().lower().rstrip(".")
            if not item:
                continue
            if "*" in item:
                raise ValueError("Wildcard '*' is not allowed in allowed_hosts")
            normalized_hosts.append(item)
        if not any(host_lower == h or host_lower.endswith(f".{h}") for h in normalized_hosts):
            raise ValueError(f"Host {host_lower!r} is not in allowed_scraper_hosts")

    if not is_ip_literal:
        try:
            infos = socket.getaddrinfo(host_lower, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        except OSError:
            infos = []
        for info in infos:
            addr = info[4][0]
            try:
                resolved_ip = ipaddress.ip_address(addr.split("%", 1)[0])
            except ValueError:
                continue
            _check_public_ip(resolved_ip, allow_loopback=allow_loopback)

    return cleaned


def fetch_url_text(
    url: str,
    *,
    selector: str | None = None,
    max_bytes: int = 200_000,
    allowed_hosts: list[str] | None = None,
    allow_loopback: bool = False,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Safely fetch an allow-listed web page with SSRF-checked redirects and optional CSS extraction."""
    current_url = validate_public_url(
        url,
        allowed_hosts=allowed_hosts,
        allow_loopback=allow_loopback,
    )
    limit = max(1, int(max_bytes))
    redirects = 0
    status_code = 0
    raw_bytes = b""
    truncated = False

    with httpx.Client(
        timeout=float(timeout),
        follow_redirects=False,
        headers={"User-Agent": "agentops-automations/0.2"},
    ) as client:
        while True:
            with client.stream("GET", current_url) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if location:
                        if redirects >= 3:
                            raise ValueError("Too many redirects fetching URL")
                        next_url = urljoin(current_url, location)
                        current_url = validate_public_url(
                            next_url,
                            allowed_hosts=allowed_hosts,
                            allow_loopback=allow_loopback,
                        )
                        redirects += 1
                        continue

                status_code = int(response.status_code)
                chunks: list[bytes] = []
                collected = 0
                for chunk in response.iter_bytes():
                    if not chunk:
                        continue
                    remaining = (limit + 1) - collected
                    if len(chunk) >= remaining:
                        chunks.append(chunk[:remaining])
                        collected += remaining
                        if collected > limit:
                            truncated = True
                            break
                    else:
                        chunks.append(chunk)
                        collected += len(chunk)
                raw_bytes = b"".join(chunks)[:limit]
                break

    html = raw_bytes.decode("utf-8", errors="replace")
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(strip=True)[:300] if soup.title else ""
    text_excerpt = " ".join(soup.get_text(separator=" ", strip=True).split())[:4000]
    html_snippet = html[:16_000]

    matched_count: int | None = None
    sample_values: list[str] = []
    if selector is not None:
        matched = soup.select(selector)
        matched_count = len(matched)
        sample_values = [item.get_text(strip=True)[:120] for item in matched[:10]]

    return {
        "url": current_url,
        "status_code": status_code,
        "title": title,
        "text_excerpt": text_excerpt,
        "html_snippet": html_snippet,
        "truncated": truncated,
        "selector": selector,
        "matched_count": matched_count,
        "sample_values": sample_values,
    }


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
    github_client: GitHubClient | None = None,
) -> dict[str, Any]:
    """Return PR diff metadata from an override, demo fixture, or the live GitHub REST API."""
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

    owns_client = github_client is None
    client = github_client if github_client is not None else GitHubClient.from_env()
    try:
        pr = client.get_pull_request(repo, pr_number)
        diff_text = client.get_pull_request_diff(repo, pr_number)
        pr_files = client.get_pull_request_files(repo, pr_number)
    finally:
        if owns_client:
            client.close()

    files = [
        str(entry["filename"])
        for entry in pr_files
        if isinstance(entry, dict) and entry.get("filename")
    ]
    if not files and diff_text:
        files = _extract_diff_files(diff_text)

    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    user = pr.get("user") if isinstance(pr.get("user"), dict) else {}
    return {
        "repo": repo,
        "pr_number": pr_number,
        "title": str(pr.get("title") or f"PR #{pr_number}"),
        "body": str(pr.get("body") or ""),
        "files": files,
        "diff": diff_text,
        "head_branch": str(head.get("ref") or ""),
        "base_branch": str(base.get("ref") or "main"),
        "head_sha": str(head.get("sha") or ""),
        "pr_url": str(pr.get("html_url") or ""),
        "author": str(user.get("login") or ""),
        "source": "github",
        "demo": False,
    }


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
            env=get_secret_stripped_env(),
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
    target_url: str | None = None,
    selector: str | None = None,
    allowed_hosts: list[str] | None = None,
    allow_loopback: bool = False,
) -> ScraperHealth:
    """Check scraper health in demo mode or against a live allow-listed `target_url`."""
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

    if not target_url or not str(target_url).strip():
        raise ValueError("target_url is required for live scraper health checks")

    fetched = fetch_url_text(
        str(target_url),
        selector=selector,
        allowed_hosts=allowed_hosts,
        allow_loopback=allow_loopback,
    )
    status_code = int(fetched["status_code"])
    matched_count = fetched["matched_count"]
    sample_values = list(fetched["sample_values"])
    healthy = status_code == 200 and (
        selector is None or (matched_count is not None and matched_count > 0)
    )
    error_message: str | None = None
    if status_code != 200:
        error_message = f"Target URL returned HTTP {status_code}."
    elif selector is not None and (matched_count or 0) == 0:
        error_message = f"CSS selector {selector!r} matched 0 elements on {fetched['url']}."

    return ScraperHealth(
        scraper_name=safe_name,
        healthy=healthy,
        status_code=status_code,
        error_message=error_message,
        failure_rate_pct=0.0 if healthy else 100.0,
        target_url=str(fetched["url"]),
        selector=selector,
        matched_count=matched_count,
        sample_values=sample_values,
    )


def open_pr_and_deploy_dev(
    scraper_name: str,
    proposed_fix: str,
    target_file: str,
    env: EnvironmentProfile,
    *,
    approved: bool = False,
    demo: bool = False,
    repo: str | None = None,
    updated_file_content: str | None = None,
    base_branch: str = "main",
    github_client: GitHubClient | None = None,
    target_url: str | None = None,
    updated_selector: str | None = None,
    run_id: str | None = None,
    deploy_workflow: str | None = None,
    dev_verify_url: str | None = None,
    issue_number: int | None = None,
    check_commands: list[str] | None = None,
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
        or any(_is_sensitive_filename(part) for part in target_file.split("/"))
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

    if not repo or not str(repo).strip():
        raise ValueError("repo is required for live PR creation")
    if updated_file_content is None or not str(updated_file_content).strip():
        raise ValueError("updated_file_content is required for live PR creation")

    clean_repo = str(repo).strip()
    short_id = re.sub(r"[^a-zA-Z0-9_-]+", "", (run_id or uuid.uuid4().hex))[:8] or uuid.uuid4().hex[:8]
    branch = f"fix/{safe_name}-{short_id}"
    commit_msg = f"fix({safe_name}): update selector/remediation"

    owns_client = github_client is None
    client = github_client if github_client is not None else GitHubClient.from_env()
    try:
        client.create_branch(clean_repo, branch, from_ref=base_branch)
        existing_sha: str | None = None
        try:
            _, existing_sha = client.get_file_content(clean_repo, target_file, ref=base_branch)
        except GitHubAPIError as exc:
            if exc.status_code != 404:
                raise

        client.upsert_file(
            clean_repo,
            target_file,
            content=updated_file_content,
            message=commit_msg,
            branch=branch,
            sha=existing_sha,
        )
        checks = client.run_pytest_on_repo_snapshot(
            clean_repo,
            branch,
            check_commands=check_commands or list(env.check_commands),
        )

        verify_url = (dev_verify_url or "").strip() or target_url
        selector_note = ""
        selector_ok = True
        if updated_selector and verify_url:
            try:
                live_check = fetch_url_text(verify_url, selector=updated_selector)
                mc = int(live_check.get("matched_count") or 0)
                samples = live_check.get("sample_values") or []
                selector_ok = mc > 0
                selector_note = (
                    f"- Live selector check (`{updated_selector}` on `{verify_url}`): "
                    f"**{mc} match(es)** (samples: {samples[:3]})"
                )
            except Exception as exc:
                selector_note = (
                    f"- Live selector check (`{updated_selector}`): "
                    f"skipped/failed ({type(exc).__name__})"
                )

        tests_ok = bool(checks.get("passed") or checks.get("no_tests"))
        if checks.get("no_tests"):
            pytest_summary = "no tests collected (exit 5)"
        elif checks.get("passed"):
            pytest_summary = "passed (exit 0)"
        else:
            pytest_summary = f"failed (exit {checks.get('returncode')})"

        stdout_tail = str(checks.get("stdout") or "")[-2000:].strip()
        stderr_tail = str(checks.get("stderr") or "")[-1000:].strip()
        output_block = "\n".join(part for part in (stdout_tail, stderr_tail) if part) or "(no output)"

        body_lines = [
            f"## Automated Scraper Remediation: `{safe_name}`",
            "",
            "### Proposed Fix",
            proposed_fix.strip(),
            "",
            "### Verification",
            f"- Target file: `{target_file}`",
            f"- Branch: `{branch}` -> `{base_branch}`",
            f"- Pytest: **{pytest_summary}**",
        ]
        if selector_note:
            body_lines.append(selector_note)
        if issue_number is not None:
            body_lines.extend(["", f"Closes #{int(issue_number)}"])
        body_lines.extend(
            [
                "",
                "<details>",
                "<summary>pytest output</summary>",
                "",
                "```text",
                output_block,
                "```",
                "</details>",
                "",
            ]
        )
        pr = client.create_pull_request(
            clean_repo,
            title=commit_msg,
            body="\n".join(body_lines),
            head=branch,
            base=base_branch,
        )
        deploy_triggered = False
        deploy_note = ""
        clean_deploy_wf = (deploy_workflow or "").strip() or None
        if clean_deploy_wf:
            try:
                client.dispatch_workflow(
                    clean_repo,
                    clean_deploy_wf,
                    ref=branch,
                    inputs={
                        "scraper": safe_name,
                        "environment": env.name,
                        "pr_number": str(pr.get("number") or ""),
                    },
                )
                deploy_triggered = True
                deploy_note = f" Dispatched dev deploy workflow `{clean_deploy_wf}` on `{branch}`."
            except (GitHubAPIError, ValueError) as exc:
                deploy_note = f" Dev deploy workflow `{clean_deploy_wf}` skipped/failed: {exc}."
    finally:
        if owns_client:
            client.close()

    pr_url = str(pr.get("html_url") or "") or None
    pr_num = pr.get("number")
    details = (
        f"Opened PR #{pr_num} on {clean_repo} ({branch} -> {base_branch}); "
        f"pytest: {pytest_summary}.{deploy_note}"
    )
    if selector_note:
        details = f"{details} {selector_note}"

    return ScraperVerification(
        verified=tests_ok and selector_ok,
        details=details,
        pr_url=pr_url,
        deployed_env=env.name,
        deploy_triggered=deploy_triggered,
        deploy_workflow=clean_deploy_wf if deploy_triggered else None,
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
