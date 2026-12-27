#!/usr/bin/env python3
"""Seed a GitHub sandbox repository with realistic targets for AgentOps live runs.

Usage:
    .venv/bin/python scripts/seed_sandbox.py --repo moshem-a/gemini-bot-sandbox [--branch main]
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agentops.config import load_dotenv_if_enabled
from agentops.cost import redact_sensitive
from agentops.github_client import GitHubAPIError, GitHubClient

_REPO_RE = re.compile(r"\A[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\Z")
_REF_RE = re.compile(r"\A[A-Za-z0-9._/-]{1,128}\Z")

FEATURE_BRANCH = "feat/invoice-batch-summary"
PR_TITLE = "feat(billing): add invoice batch summary"
PR_BODY = """## Summary

Adds `summarize_batch` to `services/billing/client.py` to aggregate invoice totals
across a list of invoice IDs.

## Verification

- [ ] Run `pytest -q tests/test_billing_client.py`
- [ ] Review HTTP timeout, error handling, and secret hygiene before merging
"""

MAIN_FILES: dict[str, str] = {
    "README.md": """# AgentOps Live Test Sandbox

This repository is an isolated sandbox for exercising AgentOps live automation workflows
powered by Google ADK 2.0 and Gemini 4:

- **PR Review Loop:** inspects open pull requests (e.g. `feat/invoice-batch-summary`),
  runs `pytest`, posts review feedback, and pushes verified fixes.
- **Scraping Fleet (HITL):** checks `scrapers/catalog_scraper.py` against
  `https://books.toscrape.com/`, diagnoses the broken CSS selector, pauses for approval,
  and opens a remediation pull request.
- **Architect Agent:** inspects the repository layout and opens an ADR pull request.

## Structure

- `services/billing/client.py` — billing HTTP client
- `tests/test_billing_client.py` — unit tests for the billing client
- `scrapers/catalog_scraper.py` — catalog price scraper (intentionally broken selector)
- `tests/test_catalog_scraper.py` — unit test for `parse_prices`
""",
    "pyproject.toml": """[project]
name = "agentops-sandbox"
version = "0.1.0"
description = "Starter sandbox repository for AgentOps live workflow testing."
requires-python = ">=3.11"
dependencies = [
    "httpx>=0.27",
    "beautifulsoup4>=4.12",
]

[project.optional-dependencies]
dev = [
    "pytest>=8.0",
]

[tool.pytest.ini_options]
pythonpath = ["."]
testpaths = ["tests"]
""",
    "services/__init__.py": '"""Internal services package."""\n',
    "services/billing/__init__.py": '"""Billing service client package."""\n',
    "services/billing/client.py": """\"\"\"HTTP client helpers for the internal billing service.\"\"\"

from __future__ import annotations

from typing import Any

import httpx


def fetch_invoice(
    invoice_id: str,
    api_token: str,
    base_url: str = "https://billing.example.com",
) -> dict[str, Any]:
    \"\"\"Fetch a single invoice by ID from the billing API.\"\"\"
    url = f"{base_url.rstrip('/')}/invoices/{invoice_id}"
    headers = {"Authorization": f"Bearer {api_token}"}
    response = httpx.get(url, headers=headers, timeout=10.0)
    response.raise_for_status()
    return dict(response.json())
""",
    "tests/test_billing_client.py": """\"\"\"Unit tests for the billing service HTTP client.\"\"\"

from __future__ import annotations

from typing import Any

import httpx
import pytest

from services.billing.client import fetch_invoice


class _DummyResponse:
    def __init__(self, payload: dict[str, Any], *, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.checked_status = False

    def raise_for_status(self) -> None:
        self.checked_status = True
        if self.status_code >= 400:
            request = httpx.Request("GET", "https://billing.example.com/invoices/inv-err")
            response = httpx.Response(self.status_code, request=request)
            raise httpx.HTTPStatusError("upstream failure", request=request, response=response)

    def json(self) -> dict[str, Any]:
        return dict(self._payload)


def test_fetch_invoice_sets_timeout_and_checks_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    resp = _DummyResponse({"id": "inv-1", "amount": 42.5})

    def fake_get(url: str, **kwargs: Any) -> _DummyResponse:
        captured["url"] = url
        captured["kwargs"] = kwargs
        return resp

    monkeypatch.setattr(httpx, "get", fake_get)
    result = fetch_invoice("inv-1", "sandbox-unit-credential")

    assert result == {"id": "inv-1", "amount": 42.5}
    assert resp.checked_status is True
    timeout = captured["kwargs"].get("timeout")
    assert timeout is not None and float(timeout) > 0


def test_fetch_invoice_raises_without_leaking_token(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_value = "sandbox-do-not-print-987654"
    resp = _DummyResponse({}, status_code=502)

    def fake_get(url: str, **kwargs: Any) -> _DummyResponse:
        return resp

    monkeypatch.setattr(httpx, "get", fake_get)
    with pytest.raises(httpx.HTTPStatusError):
        fetch_invoice("inv-err", secret_value)

    io_out = capsys.readouterr()
    assert secret_value not in io_out.out
    assert secret_value not in io_out.err
""",
    "scrapers/__init__.py": '"""Catalog scraper package."""\n',
    "scrapers/catalog_scraper.py": """\"\"\"Catalog price scraper targeting books.toscrape.com.\"\"\"

from __future__ import annotations

from bs4 import BeautifulSoup
import httpx

DEFAULT_URL = "https://books.toscrape.com/"
# Deliberately broken selector so the AgentOps scraping-fleet workflow can diagnose and fix it.
PRICE_SELECTOR = "p.broken-price-selector"


def parse_prices(html: str, selector: str = PRICE_SELECTOR) -> list[str]:
    \"\"\"Extract product price strings from catalog HTML.\"\"\"
    soup = BeautifulSoup(html, "html.parser")
    return [
        node.get_text(strip=True)
        for node in soup.select(selector)
        if node.get_text(strip=True)
    ]


def fetch_prices(url: str = DEFAULT_URL) -> list[str]:
    \"\"\"Fetch the catalog page and return extracted price strings.\"\"\"
    response = httpx.get(url, timeout=15.0, follow_redirects=False)
    response.raise_for_status()
    return parse_prices(response.text, selector=PRICE_SELECTOR)
""",
    "tests/test_catalog_scraper.py": """\"\"\"Unit tests for the catalog price scraper.\"\"\"

from __future__ import annotations

from scrapers.catalog_scraper import PRICE_SELECTOR, parse_prices

SAMPLE_HTML = \"\"\"
<html>
  <body>
    <article class="product_pod">
      <h3><a title="A Light in the Attic">A Light in the ...</a></h3>
      <div class="product_price">
        <p class="price_color">£51.77</p>
        <p class="instock availability">In stock</p>
      </div>
    </article>
  </body>
</html>
\"\"\"


def test_parse_prices_extracts_price_color() -> None:
    assert parse_prices(SAMPLE_HTML, selector="p.price_color") == ["£51.77"]
    assert parse_prices(SAMPLE_HTML, selector="p.missing") == []


def test_price_selector_is_configured() -> None:
    assert isinstance(PRICE_SELECTOR, str) and bool(PRICE_SELECTOR.strip())
""",
}

BUGGY_BILLING_CLIENT = """\"\"\"HTTP client helpers for the internal billing service.\"\"\"

from __future__ import annotations

from typing import Any

import httpx


def fetch_invoice(
    invoice_id: str,
    api_token: str,
    base_url: str = "https://billing.example.com",
) -> dict[str, Any]:
    \"\"\"Fetch a single invoice by ID from the billing API.\"\"\"
    url = f"{base_url.rstrip('/')}/invoices/{invoice_id}"
    headers = {"Authorization": f"Bearer {api_token}"}
    try:
        response = httpx.get(url, headers=headers)
        return dict(response.json())
    except Exception as exc:
        print(f"Error fetching invoice {invoice_id} using token {api_token}: {exc}")
        return {}


def summarize_batch(
    invoice_ids: list[str],
    api_token: str,
    base_url: str = "https://billing.example.com",
) -> dict[str, Any]:
    \"\"\"Fetch multiple invoices and compute their count and total amount.\"\"\"
    total = 0.0
    for invoice_id in invoice_ids:
        invoice = fetch_invoice(invoice_id, api_token, base_url=base_url)
        total += float(invoice.get("amount", 0.0))
    return {"count": len(invoice_ids), "total_amount": round(total, 2)}
"""

PR_BILLING_TEST = (
    MAIN_FILES["tests/test_billing_client.py"].replace(
        "from services.billing.client import fetch_invoice",
        "from services.billing.client import fetch_invoice, summarize_batch",
    )
    + """

def test_summarize_batch_sums_invoice_amounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = {
        "inv-1": _DummyResponse({"id": "inv-1", "amount": 10.0}),
        "inv-2": _DummyResponse({"id": "inv-2", "amount": 25.5}),
    }
    timeouts: list[Any] = []

    def fake_get(url: str, **kwargs: Any) -> _DummyResponse:
        timeouts.append(kwargs.get("timeout"))
        invoice_id = url.rsplit("/", 1)[-1]
        return responses[invoice_id]

    monkeypatch.setattr(httpx, "get", fake_get)
    summary = summarize_batch(["inv-1", "inv-2"], "sandbox-unit-credential")

    assert summary == {"count": 2, "total_amount": 35.5}
    assert all(t is not None and float(t) > 0 for t in timeouts)
    assert all(r.checked_status for r in responses.values())
"""
)


def _upsert_idempotent(
    client: GitHubClient,
    repo: str,
    path: str,
    content: str,
    message: str,
    branch: str,
) -> str:
    sha: str | None = None
    existing: str | None = None
    try:
        existing, sha = client.get_file_content(repo, path, ref=branch)
    except GitHubAPIError as exc:
        if exc.status_code not in {404, 422}:
            raise
    if existing == content:
        return "unchanged"
    client.upsert_file(
        repo,
        path,
        content=content,
        message=message,
        branch=branch,
        sha=sha,
    )
    return "updated" if sha else "created"


def _ensure_branch(
    client: GitHubClient, repo: str, new_branch: str, *, from_ref: str
) -> str:
    try:
        client.get_branch_sha(repo, new_branch)
        return "exists"
    except GitHubAPIError as exc:
        if exc.status_code != 404:
            raise
    client.create_branch(repo, new_branch, from_ref=from_ref)
    return "created"


def seed_sandbox(repo: str, branch: str = "main") -> dict[str, object]:
    """Seed ``repo`` idempotently and return created/reused PR metadata."""
    clean_repo = repo.strip()
    if not _REPO_RE.match(clean_repo):
        raise ValueError("--repo must be in owner/name format")
    clean_branch = branch.strip()
    if (
        not clean_branch
        or clean_branch.startswith("/")
        or ".." in clean_branch
        or not _REF_RE.match(clean_branch)
    ):
        raise ValueError("--branch must be a valid git branch name")

    load_dotenv_if_enabled()
    with GitHubClient.from_env() as client:
        repo_meta = client.get_repo(clean_repo)
        print(f"Verified repository: {repo_meta.get('full_name', clean_repo)}")

        for path, content in MAIN_FILES.items():
            status = _upsert_idempotent(
                client,
                clean_repo,
                path,
                content,
                message=f"chore(sandbox): seed {path}",
                branch=clean_branch,
            )
            print(f"  [{clean_branch}] {path}: {status}")

        branch_status = _ensure_branch(
            client, clean_repo, FEATURE_BRANCH, from_ref=clean_branch
        )
        print(f"Branch {FEATURE_BRANCH}: {branch_status}")

        pr_client_status = _upsert_idempotent(
            client,
            clean_repo,
            "services/billing/client.py",
            BUGGY_BILLING_CLIENT,
            message="feat(billing): add summarize_batch helper",
            branch=FEATURE_BRANCH,
        )
        print(f"  [{FEATURE_BRANCH}] services/billing/client.py: {pr_client_status}")

        pr_test_status = _upsert_idempotent(
            client,
            clean_repo,
            "tests/test_billing_client.py",
            PR_BILLING_TEST,
            message="test(billing): add summarize_batch unit test",
            branch=FEATURE_BRANCH,
        )
        print(f"  [{FEATURE_BRANCH}] tests/test_billing_client.py: {pr_test_status}")

        existing_pr: dict[str, object] | None = None
        for pr in client.list_pull_requests(clean_repo, state="open", per_page=50):
            head_ref = pr.get("head", {}).get("ref") if isinstance(pr.get("head"), dict) else None
            base_ref = pr.get("base", {}).get("ref") if isinstance(pr.get("base"), dict) else None
            if head_ref == FEATURE_BRANCH and base_ref == clean_branch:
                existing_pr = pr
                break

        if existing_pr is not None:
            pr_data = existing_pr
            pr_action = "existing"
        else:
            pr_data = client.create_pull_request(
                clean_repo,
                title=PR_TITLE,
                body=PR_BODY,
                head=FEATURE_BRANCH,
                base=clean_branch,
            )
            pr_action = "created"

    pr_number = pr_data.get("number")
    pr_url = pr_data.get("html_url")

    print("\nSandbox ready!")
    print(f"  PR ({pr_action}) : #{pr_number} — {pr_url}")
    print("\nNext commands:")
    print(
        f"  .venv/bin/python -m agentops.cli run pr-review "
        f"--repo {clean_repo} --pr {pr_number}"
    )
    print(
        f"  .venv/bin/python -m agentops.cli run scraping-fleet "
        f"--scraper catalog-scraper --repo {clean_repo} "
        f"--url https://books.toscrape.com/ "
        f"--selector p.broken-price-selector "
        f"--target-file scrapers/catalog_scraper.py"
    )
    return {
        "repo": clean_repo,
        "branch": clean_branch,
        "pr_number": pr_number,
        "pr_url": pr_url,
        "pr_action": pr_action,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Seed a GitHub sandbox repository for AgentOps live tests."
    )
    parser.add_argument(
        "--repo",
        required=True,
        help="Target GitHub repository in owner/name format (e.g. moshem-a/gemini-bot-sandbox).",
    )
    parser.add_argument(
        "--branch",
        default="main",
        help="Default branch name to seed (default: main).",
    )
    args = parser.parse_args(argv)
    try:
        seed_sandbox(args.repo, args.branch)
    except Exception as exc:
        print(f"Error: {redact_sensitive(str(exc)) or type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
