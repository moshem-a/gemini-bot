"""Tests for FastAPI server security controls, webhooks, rate limiting, and static repo checks."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentops.config import REPO_ROOT, AppSettings, get_settings
from agentops.server import InMemoryRateLimiter, create_app, verify_github_signature

SCAN_EXTENSIONS = {".py", ".yaml", ".json", ".md", ".sh"}
SKIP_DIR_NAMES = {".venv", ".git", ".pytest_cache", "__pycache__", ".agentops", "outputs", "node_modules"}

# Build forbidden patterns via concatenation so this test file itself contains no literal matches.
FORBIDDEN_ADK_PATTERNS = [
    ("Loop" + "Agent", re.compile(r"\bLoop" + r"Agent\b")),
    ("Sequential" + "Agent", re.compile(r"\bSequential" + r"Agent\b")),
    ("Parallel" + "Agent", re.compile(r"\bParallel" + r"Agent\b")),
]
FORBIDDEN_MODEL_PATTERN = re.compile(r"gemini-" + r"[123]\.")
FORBIDDEN_SHELL_PATTERN = re.compile(r"shell\s*=\s*" + r"True")
FORBIDDEN_YAML_LOAD_PATTERN = re.compile(r"yaml\." + r"load\s*\(")
FORBIDDEN_SECRET_PATTERNS = [
    ("Google API key", re.compile(r"AI" + r"za[0-9A-Za-z_-]{20,}")),
    ("GitHub classic token", re.compile(r"gh" + r"p_")),
    # Require a token char after prefix so the redactor regex literal in agentops/cost.py does not self-match.
    ("GitHub fine-grained token", re.compile(r"github_" + r"pat_[0-9A-Za-z_]")),
]
WILDCARD_BIND = "0.0." + "0.0"


def _make_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    api_token: str | None = "test-bearer-token-xyz",
    github_webhook_secret: str | None = "test-webhook-secret",
    rate_limit_rpm: int = 60,
    default_demo: bool = True,
    allowed_origins: list[str] | None = None,
) -> AppSettings:
    log_path = tmp_path / "runs.jsonl"
    monkeypatch.setenv("AGENTOPS_RUNS_LOG", str(log_path))
    monkeypatch.delenv("AGENTOPS_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("AGENTOPS_HOST", raising=False)
    base = get_settings()
    return replace(
        base,
        api_token=api_token,
        github_webhook_secret=github_webhook_secret,
        rate_limit_rpm=rate_limit_rpm,
        default_demo=default_demo,
        runs_log_path=log_path,
        allowed_origins=allowed_origins or ["http://127.0.0.1:8000", "http://localhost:8000"],
    )


def _sign_github(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _assert_security_headers(headers) -> None:
    csp = headers.get("Content-Security-Policy", "")
    assert "default-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert headers.get("X-Content-Type-Options") == "nosniff"
    assert headers.get("X-Frame-Options") == "DENY"
    assert headers.get("Permissions-Policy")
    assert headers.get("Referrer-Policy")
    assert headers.get("Cache-Control") == "no-store"


def test_healthz_unauthenticated_and_security_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path, monkeypatch, api_token=None)
    client = TestClient(create_app(settings=settings, mount_adk=False))

    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    _assert_security_headers(resp.headers)


def test_fail_closed_auth_when_token_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path, monkeypatch, api_token=None)
    client = TestClient(create_app(settings=settings, mount_adk=False))

    for method, path in (
        ("GET", "/api/v1/environments"),
        ("GET", "/api/v1/bots"),
        ("GET", "/api/v1/models"),
        ("GET", "/api/v1/cost-report"),
        ("POST", "/api/v1/runs"),
    ):
        resp = client.request(method, path, json={"workflow": "pr_review", "demo": True} if method == "POST" else None)
        assert resp.status_code == 401, f"{method} {path} should fail closed with 401, got {resp.status_code}"
        _assert_security_headers(resp.headers)


def test_bearer_auth_valid_and_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path, monkeypatch, api_token="correct-secret-token")
    client = TestClient(create_app(settings=settings, mount_adk=False))

    assert client.get("/api/v1/environments").status_code == 401
    assert client.get("/api/v1/environments", headers={"Authorization": "Bearer wrong-token"}).status_code == 401
    assert client.get("/api/v1/environments", headers={"Authorization": "Basic abc"}).status_code == 401

    ok = client.get(
        "/api/v1/environments",
        headers={"Authorization": "Bearer correct-secret-token"},
    )
    assert ok.status_code == 200
    env_names = {e["name"] for e in ok.json()["environments"]}
    assert {"dev-python", "dev-scraper"}.issubset(env_names)
    _assert_security_headers(ok.headers)


def test_post_runs_validation_and_workflows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path, monkeypatch, api_token="tok-123")
    client = TestClient(create_app(settings=settings, mount_adk=False))
    headers = {"Authorization": "Bearer tok-123"}

    # Unknown field rejected by Pydantic extra="forbid" -> 422.
    bad = client.post(
        "/api/v1/runs",
        headers=headers,
        json={"workflow": "pr_review", "demo": True, "unexpected_field": 1},
    )
    assert bad.status_code == 422

    # Missing required payload fields for architect -> 400 (no stack trace).
    missing = client.post(
        "/api/v1/runs",
        headers=headers,
        json={"workflow": "architect", "demo": True, "payload": {}},
    )
    assert missing.status_code == 400
    assert "Traceback" not in missing.text

    # PR review demo completes.
    pr = client.post(
        "/api/v1/runs",
        headers=headers,
        json={"workflow": "pr_review", "environment": "dev-python", "demo": True},
    )
    assert pr.status_code == 200
    pr_body = pr.json()
    assert pr_body["status"] == "completed"
    assert pr_body["iterations"] == 2
    assert pr_body["output"]["verdict"]["approved"] is True

    # Scraping fleet without approved=True (and with environment omitted -> defaults to dev-scraper)
    # stops at awaiting_approval.
    scrape = client.post(
        "/api/v1/runs",
        headers=headers,
        json={
            "workflow": "scraping_fleet",
            "demo": True,
            "approved": False,
        },
    )
    assert scrape.status_code == 200
    scrape_body = scrape.json()
    assert scrape_body["status"] == "awaiting_approval"
    assert scrape_body["hitl_pending_action"]


def test_github_webhook_security_and_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 503 when webhook secret is unset.
    unset_settings = _make_settings(tmp_path, monkeypatch, github_webhook_secret=None)
    unset_client = TestClient(create_app(settings=unset_settings, mount_adk=False))
    resp_503 = unset_client.post("/webhooks/github", content=b"{}", headers={"Content-Type": "application/json"})
    assert resp_503.status_code == 503

    secret = "whsec-unit-test-secret"
    settings = _make_settings(tmp_path, monkeypatch, github_webhook_secret=secret, default_demo=True)
    client = TestClient(create_app(settings=settings, mount_adk=False))

    ping_body = json.dumps({"zen": "Keep it simple"}).encode("utf-8")
    # Missing signature -> 401.
    assert client.post("/webhooks/github", content=ping_body).status_code == 401
    # Bad signature -> 401.
    assert (
        client.post(
            "/webhooks/github",
            content=ping_body,
            headers={"X-Hub-Signature-256": "sha256=" + "0" * 64, "X-GitHub-Event": "ping"},
        ).status_code
        == 401
    )
    # Wrong prefix -> 401.
    assert not verify_github_signature(ping_body, "sha1=deadbeef", secret)
    assert not verify_github_signature(ping_body, _sign_github(ping_body, secret), "")

    # Valid ping -> 200 pong.
    ping_ok = client.post(
        "/webhooks/github",
        content=ping_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "ping",
            "X-Hub-Signature-256": _sign_github(ping_body, secret),
        },
    )
    assert ping_ok.status_code == 200
    assert ping_ok.json()["status"] == "pong"

    # Valid pull_request (opened) -> 200 receipt.
    pr_payload = json.dumps(
        {
            "action": "opened",
            "number": 7,
            "repository": {"full_name": "client/service-a"},
            "pull_request": {"number": 7, "title": "Fix timeout"},
        }
    ).encode("utf-8")
    pr_ok = client.post(
        "/webhooks/github",
        content=pr_payload,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign_github(pr_payload, secret),
        },
    )
    assert pr_ok.status_code == 200
    assert pr_ok.json()["status"] == "completed"

    # Payload > 1 MB -> 413.
    oversized = b"x" * (1_048_576 + 1)
    big_resp = client.post(
        "/webhooks/github",
        content=oversized,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "ping",
            "X-Hub-Signature-256": _sign_github(oversized, secret),
        },
    )
    assert big_resp.status_code == 413


def test_disallowed_http_methods_return_405(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path, monkeypatch, api_token="tok")
    client = TestClient(create_app(settings=settings, mount_adk=False))

    for method, path in (
        ("DELETE", "/api/v1/environments"),
        ("PUT", "/healthz"),
        ("PATCH", "/api/v1/runs"),
    ):
        resp = client.request(method, path)
        assert resp.status_code == 405, f"{method} {path} returned {resp.status_code}"
        _assert_security_headers(resp.headers)


def test_rate_limiter_unit_and_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limiter = InMemoryRateLimiter(max_requests=2, window_seconds=60, max_keys=3)
    assert limiter.allow("k1", now=100.0) is True
    assert limiter.allow("k1", now=101.0) is True
    assert limiter.allow("k1", now=102.0) is False
    # After window expires, allowed again.
    assert limiter.allow("k1", now=161.0) is True

    # Bound tracked keys to max_keys=3 (adding k2, k3, k4 evicts oldest key).
    assert limiter.allow("k2", now=162.0) is True
    assert limiter.allow("k3", now=163.0) is True
    assert limiter.allow("k4", now=164.0) is True
    assert limiter.allow("k5", now=165.0) is True
    dict_attrs = [v for v in vars(limiter).values() if isinstance(v, dict)]
    assert dict_attrs, "Expected InMemoryRateLimiter to store tracked keys in a dict"
    assert all(len(d) <= 3 for d in dict_attrs), "Tracked keys exceeded max_keys=3"

    # HTTP integration: returns 429 after rate_limit_rpm; /healthz remains exempt.
    settings = _make_settings(tmp_path, monkeypatch, api_token="tok", rate_limit_rpm=3)
    client = TestClient(create_app(settings=settings, mount_adk=False))
    headers = {"Authorization": "Bearer tok"}
    assert client.get("/api/v1/environments", headers=headers).status_code == 200
    assert client.get("/api/v1/environments", headers=headers).status_code == 200
    assert client.get("/api/v1/environments", headers=headers).status_code == 200
    limited = client.get("/api/v1/environments", headers=headers)
    assert limited.status_code == 429
    _assert_security_headers(limited.headers)
    assert client.get("/healthz").status_code == 200


def test_app_settings_defaults_and_rejects_wildcard_cors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTOPS_HOST", raising=False)
    monkeypatch.delenv("AGENTOPS_ALLOWED_ORIGINS", raising=False)
    defaults = get_settings()
    assert defaults.host == "127.0.0.1"
    assert "*" not in defaults.allowed_origins

    for bad_origins in ("*", "http://localhost:8000,*", " * "):
        monkeypatch.setenv("AGENTOPS_ALLOWED_ORIGINS", bad_origins)
        with pytest.raises(ValueError):
            get_settings()


def test_create_app_with_adk_mounted_and_auth_protected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path, monkeypatch, api_token=None)
    app = create_app(settings=settings, mount_adk=True, web=False)
    client = TestClient(app)

    assert client.get("/healthz").status_code == 200
    # /adk* must also fail closed when api_token is unset.
    assert client.get("/adk/list-apps").status_code == 401

    authed_settings = _make_settings(tmp_path, monkeypatch, api_token="adk-tok")
    authed_client = TestClient(create_app(settings=authed_settings, mount_adk=True, web=False))
    resp = authed_client.get("/adk/list-apps", headers={"Authorization": "Bearer adk-tok"})
    assert resp.status_code == 200


def _iter_repo_files() -> list[Path]:
    files: list[Path] = []
    for path in REPO_ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(REPO_ROOT).parts
        if any(part in SKIP_DIR_NAMES or part.endswith(".egg-info") for part in rel_parts):
            continue
        if path.suffix.lower() in SCAN_EXTENSIONS:
            files.append(path)
    return sorted(files)


def test_cloudrun_iam_oidc_auth_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    import time

    def _make_jwt(claims: dict[str, object], sig: str = "SIGNATURE_REMOVED_BY_GOOGLE") -> str:
        hdr = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
        body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
        return f"{hdr}.{body}.{sig}"

    allowed_sa = "service-880601596687@gcp-sa-discoveryengine.iam.gserviceaccount.com"
    valid_claims = {
        "iss": "https://accounts.google.com",
        "email": allowed_sa,
        "email_verified": True,
        "exp": int(time.time()) + 300,
    }
    tok = _make_jwt(valid_claims)

    settings = replace(
        _make_settings(tmp_path, monkeypatch, api_token="static-tok"),
        trust_cloudrun_iam=True,
        allowed_oidc_emails=[allowed_sa],
    )
    client = TestClient(create_app(settings=settings, mount_adk=False))

    # Fail closed when K_SERVICE is unset (local / non-Cloud Run).
    monkeypatch.delenv("K_SERVICE", raising=False)
    assert client.get("/api/v1/environments", headers={"Authorization": f"Bearer {tok}"}).status_code == 401
    assert client.get("/api/v1/environments", headers={"X-Serverless-Authorization": f"Bearer {tok}"}).status_code == 401

    # On Cloud Run (K_SERVICE set), both Authorization and X-Serverless-Authorization succeed.
    monkeypatch.setenv("K_SERVICE", "agentops-prod")
    assert client.get("/api/v1/environments", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
    assert client.get("/api/v1/environments", headers={"X-Serverless-Authorization": f"Bearer {tok}"}).status_code == 200
    assert client.get("/api/v1/environments", headers={"X-Serverless-Authorization": f"bearer {tok}"}).status_code == 200
    assert client.get("/auth/me", headers={"X-Serverless-Authorization": f"Bearer {tok}"}).json()["authenticated"] is True

    # Reject forged signature, wrong email, unverified email, expired token, untrusted Origin.
    for bad in (
        _make_jwt(valid_claims, sig="forged"),
        _make_jwt({**valid_claims, "email": "evil@example.com"}),
        _make_jwt({**valid_claims, "email_verified": False}),
        _make_jwt({**valid_claims, "exp": int(time.time()) - 600}),
        _make_jwt({**valid_claims, "iss": "https://evil.example.com"}),
    ):
        assert client.get("/api/v1/environments", headers={"Authorization": f"Bearer {bad}"}).status_code == 401

    assert (
        client.get(
            "/api/v1/environments",
            headers={"X-Serverless-Authorization": f"Bearer {tok}", "Origin": "https://evil.example.com"},
        ).status_code
        == 403
    )


def test_static_repo_security_and_hygiene_checks() -> None:
    violations: list[str] = []
    files = _iter_repo_files()
    assert files, "Expected repository files to scan"

    for path in files:
        rel = path.relative_to(REPO_ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")

        for label, pattern in FORBIDDEN_ADK_PATTERNS:
            if pattern.search(text):
                violations.append(f"{rel}: forbidden deprecated ADK class {label}")
        if FORBIDDEN_MODEL_PATTERN.search(text):
            violations.append(f"{rel}: forbidden pre-v4 Gemini model reference")
        if FORBIDDEN_SHELL_PATTERN.search(text):
            violations.append(f"{rel}: forbidden shell execution flag")
        if FORBIDDEN_YAML_LOAD_PATTERN.search(text):
            violations.append(f"{rel}: forbidden unsafe yaml loader (use safe_load)")
        for label, pattern in FORBIDDEN_SECRET_PATTERNS:
            if pattern.search(text):
                violations.append(f"{rel}: forbidden secret-like token ({label})")

        if rel.startswith("agentops/") and path.suffix == ".py":
            if WILDCARD_BIND in text:
                violations.append(f"{rel}: forbidden wildcard bind address in agentops/*.py")

    assert not violations, "Static scan violations:\n" + "\n".join(violations)
