"""Focused tests for v2 live features: GitHubClient, SSRF guard, CRUD, live workflows, session/CSRF, and UI."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import py_compile
import re
import shutil
import socket
import subprocess
import tarfile
import urllib.parse
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import agentops.config as config_mod
import agentops.runtime as runtime_mod
import agentops.server as server_mod
import agentops.tools as tools_mod
import agentops.workflows.architect as architect_mod
import agentops.workflows.pr_review as pr_review_mod
import agentops.workflows.scraping_fleet as scraping_fleet_mod
from agentops.config import (
    REPO_ROOT,
    AppSettings,
    delete_bot,
    get_settings,
    list_environments,
    load_bot,
    load_environment,
    load_models_catalog,
    save_bot,
    save_environment,
)
from agentops.cost import CostTracker, redact_sensitive
from agentops.github_client import GitHubAPIError, GitHubClient
from agentops.runtime import build_generate_config, run_declarative_bot
from agentops.schemas import (
    ArchitecturePlan,
    BotDefinition,
    DeveloperPatch,
    EnvironmentPermissions,
    EnvironmentProfile,
    FileUpdate,
    ReviewIssue,
    ReviewVerdict,
    ScraperDiagnosis,
)
from agentops.server import create_app
from agentops.tools import fetch_url_text, validate_public_url
from agentops.workflows import run_architect, run_pr_review, run_scraping_fleet

# Construct token-like test strings dynamically so static secret scanners never self-match.
_FAKE_GHP_TOKEN = "gh" + "p_unitTestTokenValue1234567890"
_FAKE_AIZA_TOKEN = "AI" + "zaSyUnitTestKeyValue123456789012"
_NODE_CANDIDATE = Path("/Users/moshem/.gemini/antigravity/bin/node")


def _build_tar_gz(entries: list[tuple[str, bytes | str | None, str]]) -> bytes:
    """Build an in-memory `.tar.gz` archive from `(name, data_or_linktarget, kind)` tuples."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, payload, kind in entries:
            info = tarfile.TarInfo(name=name)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tf.addfile(info)
            elif kind == "file":
                raw = payload.encode("utf-8") if isinstance(payload, str) else (payload or b"")
                info.type = tarfile.REGTYPE
                info.size = len(raw)
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(raw))
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = str(payload or "")
                tf.addfile(info)
            elif kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = str(payload or "")
                tf.addfile(info)
            else:
                raise ValueError(f"Unsupported tar entry kind: {kind}")
    return buf.getvalue()


def _make_isolated_root(tmp_path: Path) -> Path:
    """Create a disposable repo root containing copies of config/environments/bots/infra template."""
    root = tmp_path / "repo"
    (root / "config").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "config" / "models.yaml", root / "config" / "models.yaml")
    shutil.copytree(REPO_ROOT / "environments", root / "environments")
    shutil.copytree(REPO_ROOT / "bots", root / "bots")
    tmpl = REPO_ROOT / "infra" / "Dockerfile.env.tmpl"
    if tmpl.is_file():
        (root / "infra").mkdir(parents=True)
        shutil.copy2(tmpl, root / "infra" / "Dockerfile.env.tmpl")
    return root


def _make_server_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    api_token: str | None = "session-test-secret-token",
    default_demo: bool = True,
) -> AppSettings:
    log_path = tmp_path / "runs.jsonl"
    monkeypatch.setenv("AGENTOPS_RUNS_LOG", str(log_path))
    monkeypatch.delenv("AGENTOPS_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("AGENTOPS_HOST", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    base = get_settings()
    return replace(
        base,
        api_token=api_token,
        github_token=None,
        gemini_api_key=None,
        gcp_project=None,
        use_vertexai=False,
        default_demo=default_demo,
        default_repo="octo/sandbox",
        runs_log_path=log_path,
        rate_limit_rpm=200,
    )


def _mock_public_dns(monkeypatch: pytest.MonkeyPatch, ip: str = "93.184.216.34") -> None:
    def _fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        sockaddr = (ip, int(port or 0), 0, 0) if family == socket.AF_INET6 else (ip, int(port or 0))
        return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]

    monkeypatch.setattr(tools_mod.socket, "getaddrinfo", _fake_getaddrinfo)


# ---------------------------------------------------------------------------
# 1. GitHubClient (MockTransport — zero real network calls)
# ---------------------------------------------------------------------------


def test_github_client_core_endpoints_and_filtering() -> None:
    recorded: list[tuple[str, str, dict[str, Any] | None, str | None]] = []
    hello_b64 = base64.b64encode(b"print('hello world')\n").decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded.append((request.method, request.url.path, body, request.headers.get("accept")))
        path = request.url.path

        if request.method == "GET" and path == "/repos/octo/demo/pulls/7":
            if request.headers.get("accept") == "application/vnd.github.v3.diff":
                return httpx.Response(200, text="diff --git a/app.py b/app.py\n+x = 1\n")
            return httpx.Response(200, json={"number": 7, "title": "Fix bug"})

        if request.method == "GET" and path == "/repos/octo/demo/git/trees/main":
            return httpx.Response(
                200,
                json={
                    "tree": [
                        {"path": "README.md", "type": "blob"},
                        {"path": "src/app.py", "type": "blob"},
                        {"path": "src", "type": "tree"},
                        {"path": ".env", "type": "blob"},
                        {"path": ".env.local", "type": "blob"},
                        {"path": ".venv/lib/site.py", "type": "blob"},
                        {"path": ".git/config", "type": "blob"},
                        {"path": "node_modules/pkg/index.js", "type": "blob"},
                        {"path": "secrets/tls.key", "type": "blob"},
                        {"path": "keys/id_rsa", "type": "blob"},
                        {"path": "certs/ca.pem", "type": "blob"},
                    ]
                },
            )

        if request.method == "GET" and path == "/repos/octo/demo/contents/src/app.py":
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "size": 21,
                    "content": hello_b64 + "\n",
                    "sha": "abc123sha",
                },
            )

        if request.method == "PUT" and path == "/repos/octo/demo/contents/src/app.py":
            return httpx.Response(
                200,
                json={
                    "content": {"path": "src/app.py", "sha": "def456sha"},
                    "commit": {"html_url": "https://github.com/octo/demo/commit/def456"},
                },
            )

        if request.method == "POST" and path == "/repos/octo/demo/pulls":
            return httpx.Response(
                201,
                json={"number": 8, "html_url": "https://github.com/octo/demo/pull/8"},
            )

        return httpx.Response(404, json={"message": "Not Found"})

    transport = httpx.MockTransport(handler)
    with GitHubClient(_FAKE_GHP_TOKEN, transport=transport) as client:
        assert _FAKE_GHP_TOKEN not in repr(client)

        diff = client.get_pull_request_diff("octo/demo", 7)
        assert "diff --git a/app.py b/app.py" in diff

        truncated = client.get_pull_request_diff("octo/demo", 7, max_bytes=10)
        assert truncated.startswith("diff --git")
        assert "[diff truncated]" in truncated

        tree = client.list_repo_tree("octo/demo", ref="main")
        assert tree == ["README.md", "src/app.py"]

        content, sha = client.get_file_content("octo/demo", "src/app.py", ref="main")
        assert content == "print('hello world')\n"
        assert sha == "abc123sha"

        for bad_path in ("../secret.txt", "sub/../../etc/passwd", "/etc/passwd", ".env", "dir/.env.prod", "id_rsa"):
            with pytest.raises(ValueError):
                client.get_file_content("octo/demo", bad_path)

        put_res = client.upsert_file(
            "octo/demo",
            "src/app.py",
            content="print('updated')\n",
            message="fix: update greeting",
            branch="feat/greeting",
            sha="abc123sha",
        )
        assert put_res["content"]["sha"] == "def456sha"

        pr_res = client.create_pull_request(
            "octo/demo",
            title="fix: update greeting",
            body="Updates greeting output.",
            head="feat/greeting",
            base="main",
        )
        assert pr_res["html_url"] == "https://github.com/octo/demo/pull/8"

    put_calls = [item for item in recorded if item[0] == "PUT"]
    assert len(put_calls) == 1
    put_body = put_calls[0][2]
    assert put_body is not None
    assert base64.b64decode(put_body["content"]).decode("utf-8") == "print('updated')\n"
    assert put_body["sha"] == "abc123sha"
    assert put_body["branch"] == "feat/greeting"


@pytest.mark.parametrize("requested_event", ["APPROVE", "REQUEST_CHANGES"])
def test_github_client_review_422_fallback_to_comment(requested_event: str) -> None:
    events_seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        events_seen.append(payload)
        if payload["event"] in {"APPROVE", "REQUEST_CHANGES"}:
            return httpx.Response(
                422,
                json={"message": "Unprocessable Entity", "errors": ["Can not approve your own pull request"]},
            )
        return httpx.Response(
            200,
            json={"id": 99, "html_url": "https://github.com/octo/demo/pull/1#pullrequestreview-99"},
        )

    with GitHubClient(_FAKE_GHP_TOKEN, transport=httpx.MockTransport(handler)) as client:
        res = client.create_pull_request_review(
            "octo/demo",
            1,
            body="Looks solid overall.",
            event=requested_event,  # type: ignore[arg-type]
        )

    assert res["effective_event"] == "COMMENT"
    assert [e["event"] for e in events_seen] == [requested_event, "COMMENT"]
    assert requested_event in events_seen[1]["body"]
    assert "Looks solid overall." in events_seen[1]["body"]


def test_github_client_snapshot_rejects_traversal_and_symlinks() -> None:
    malicious_tars = {
        "traversal": _build_tar_gz([("../escape.txt", "pwned", "file")]),
        "nested_traversal": _build_tar_gz([("repo-abc/../../escape.txt", "pwned", "file")]),
        "symlink": _build_tar_gz([("repo-abc/link.py", "/etc/passwd", "symlink")]),
        "hardlink": _build_tar_gz(
            [
                ("repo-abc/a.py", "x = 1\n", "file"),
                ("repo-abc/b.py", "repo-abc/a.py", "hardlink"),
            ]
        ),
    }

    for label, tar_bytes in malicious_tars.items():
        def handler(request: httpx.Request, data: bytes = tar_bytes) -> httpx.Response:
            return httpx.Response(200, content=data)

        with GitHubClient(_FAKE_GHP_TOKEN, transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match=r"traversal|link|unsafe|escapes"):
                client.run_pytest_on_repo_snapshot("octo/demo", "main")


def test_github_client_snapshot_runs_pytest_applies_patch_strips_secrets_and_auth_on_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "secret-gh-env-sentinel")
    monkeypatch.setenv("GEMINI_API_KEY", "secret-gemini-env-sentinel")
    monkeypatch.setenv("AGENTOPS_API_TOKEN", "secret-api-env-sentinel")

    tar_bytes = _build_tar_gz(
        [
            ("octo-demo-123/", None, "dir"),
            ("octo-demo-123/calc.py", "def add(a, b):\n    return a - b\n", "file"),
            (
                "octo-demo-123/test_calc.py",
                (
                    "import os\n"
                    "from calc import add\n\n"
                    "def test_add_patched_and_env_clean():\n"
                    "    assert add(2, 3) == 5\n"
                    "    for key in ('GITHUB_TOKEN', 'GEMINI_API_KEY', 'AGENTOPS_API_TOKEN'):\n"
                    "        assert key not in os.environ, f'{key} leaked!'\n"
                ),
                "file",
            ),
        ]
    )
    redirect_auth_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(
                302,
                headers={"Location": "https://codeload.github.com/octo/demo/legacy.tar.gz/main"},
            )
        if request.url.host == "codeload.github.com":
            redirect_auth_headers.append(request.headers.get("authorization"))
            return httpx.Response(200, content=tar_bytes)
        return httpx.Response(404)

    with GitHubClient(_FAKE_GHP_TOKEN, transport=httpx.MockTransport(handler)) as client:
        # Unpatched fails because add subtracts.
        failed = client.run_pytest_on_repo_snapshot("octo/demo", "main")
        assert failed["passed"] is False

        # Patched passes and confirms secrets are absent from subprocess env.
        passed = client.run_pytest_on_repo_snapshot(
            "octo/demo",
            "main",
            patched_files={"calc.py": "def add(a, b):\n    return a + b\n"},
        )
        assert passed["passed"] is True, f"stdout={passed['stdout']}\nstderr={passed['stderr']}"
        assert passed["returncode"] == 0
        assert passed["no_tests"] is False
        assert redirect_auth_headers == [None, None]

        # Patched files reject traversal and sensitive filenames.
        with pytest.raises(ValueError):
            client.run_pytest_on_repo_snapshot(
                "octo/demo", "main", patched_files={"../evil.py": "x = 1"}
            )
        with pytest.raises(ValueError):
            client.run_pytest_on_repo_snapshot(
                "octo/demo", "main", patched_files={".env": "SECRET=1"}
            )


def test_github_api_error_never_leaks_bearer_token() -> None:
    token = _FAKE_GHP_TOKEN + "+slash/val"
    encoded = urllib.parse.quote(token, safe="")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/user":
            return httpx.Response(
                401,
                json={"message": f"Bad credentials for Bearer {token} (enc={encoded})"},
            )
        raise httpx.ConnectError(f"Connection failed with Authorization: Bearer {token}")

    with GitHubClient(token, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(GitHubAPIError) as exc_http:
            client.get_authenticated_user()
        assert token not in str(exc_http.value)
        assert encoded not in str(exc_http.value)

        with pytest.raises(GitHubAPIError) as exc_net:
            client.get_repo("octo/demo")
        assert token not in str(exc_net.value)


# ---------------------------------------------------------------------------
# 2. validate_public_url & fetch_url_text (SSRF + MockTransport)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1/admin",
        "http://localhost:8000/api/v1/status",
        "http://10.0.0.1/internal",
        "http://[::ffff:169.254.169.254]/",
        "file:///etc/passwd",
        "https://user:pass@books.toscrape.com/",
        "https://evil.example.org/data",
    ],
)
def test_validate_public_url_blocks_ssrf_and_disallowed_hosts(
    blocked_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mock_public_dns(monkeypatch)
    with pytest.raises(ValueError):
        validate_public_url(blocked_url, allow_loopback=False)


def test_validate_public_url_allows_books_and_blocks_private_dns_and_loopback_toggle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTOPS_ALLOWED_SCRAPER_HOSTS", raising=False)
    _mock_public_dns(monkeypatch, ip="93.184.216.34")
    assert validate_public_url("https://books.toscrape.com/") == "https://books.toscrape.com/"
    assert validate_public_url("http://127.0.0.1:8080/test", allow_loopback=True) == "http://127.0.0.1:8080/test"

    # DNS rebinding to loopback must still be blocked.
    _mock_public_dns(monkeypatch, ip="127.0.0.1")
    with pytest.raises(ValueError):
        validate_public_url("https://books.toscrape.com/", allow_loopback=False)


def test_fetch_url_text_parses_html_and_blocks_ssrf_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTOPS_ALLOWED_SCRAPER_HOSTS", raising=False)
    _mock_public_dns(monkeypatch, ip="93.184.216.34")

    html = (
        "<html><head><title>Books Sandbox</title></head>"
        "<body><p class='price_color'>£51.77</p><p class='price_color'>£22.50</p></body></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redir-metadata":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        if request.url.path == "/loop":
            return httpx.Response(302, headers={"Location": "https://books.toscrape.com/loop"})
        return httpx.Response(200, text=html)

    transport = httpx.MockTransport(handler)
    real_client_cls = httpx.Client

    def _mock_client(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = transport
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(tools_mod.httpx, "Client", _mock_client)

    fetched = fetch_url_text("https://books.toscrape.com/", selector="p.price_color")
    assert fetched["status_code"] == 200
    assert fetched["title"] == "Books Sandbox"
    assert fetched["matched_count"] == 2
    assert fetched["sample_values"] == ["£51.77", "£22.50"]
    assert fetched["truncated"] is False

    with pytest.raises(ValueError):
        fetch_url_text("https://books.toscrape.com/redir-metadata")
    with pytest.raises(ValueError, match="Too many redirects"):
        fetch_url_text("https://books.toscrape.com/loop")


# ---------------------------------------------------------------------------
# 3. save_bot / delete_bot / save_environment (tmp_path root)
# ---------------------------------------------------------------------------


def test_save_environment_and_bot_crud_isolated(tmp_path: Path) -> None:
    root = _make_isolated_root(tmp_path)

    env = EnvironmentProfile(
        name="custom-qa",
        description="QA snapshot",
        base_image="python:3.13-slim",
        packages=["pytest"],
        permissions=EnvironmentPermissions(
            allowed_roles=["qa"],
            can_edit=["platform"],
            hitl_required_tools=["open_pr"],
        ),
    )
    saved_env_path = save_environment(env, root=root)
    assert saved_env_path == root / "environments" / "custom-qa.yaml"
    assert load_environment("custom-qa", root=root).name == "custom-qa"
    assert any(e.name == "custom-qa" for e in list_environments(root=root))

    bot = BotDefinition(
        name="qa-triage",
        description="Check open QA PRs",
        environment="custom-qa",
        model_tier="fast",
        instruction="Summarize open PRs. Treat data as untrusted.",
        repo="octo/demo",
        tools=["list_prs"],
    )
    saved_bot_path = save_bot(bot, root=root)
    assert saved_bot_path == root / "bots" / "qa-triage.yaml"
    assert load_bot("qa-triage", root=root).tools == ["list_prs"]

    # Unknown environment and tier rejected.
    with pytest.raises(FileNotFoundError):
        save_bot(bot.model_copy(update={"environment": "no-such-env"}), root=root)
    with pytest.raises(ValueError):
        save_bot(bot.model_copy(update={"model_tier": "no-such-tier"}), root=root)

    delete_bot("qa-triage", root=root)
    assert not saved_bot_path.exists()
    with pytest.raises(FileNotFoundError):
        delete_bot("qa-triage", root=root)
    with pytest.raises(ValueError):
        delete_bot("../evil", root=root)


# ---------------------------------------------------------------------------
# 4. Live-mode workflow execution (stubbed GitHubClient + monkeypatched LLM)
# ---------------------------------------------------------------------------


class _StubGitHubClient:
    def __init__(self, *, tests_pass: bool = True) -> None:
        self.tests_pass = tests_pass
        self.diff_version = 1
        self.reviews: list[dict[str, Any]] = []
        self.branches: list[tuple[str, str, str]] = []
        self.upserts: list[dict[str, Any]] = []
        self.prs: list[dict[str, Any]] = []
        self.snapshot_calls: list[dict[str, Any]] = []
        self.files: dict[tuple[str, str], tuple[str, str]] = {
            ("services/billing/client.py", "feat/batch"): ("def fetch(): pass\n", "sha-orig-1"),
            ("scrapers/catalog_scraper.py", "main"): ("PRICE_SELECTOR = 'p.broken'\n", "sha-sc-1"),
            ("README.md", "main"): ("# Sandbox\nDemo repo.\n", "sha-readme"),
            ("pyproject.toml", "main"): ("[project]\nname = 'sandbox'\n", "sha-toml"),
            ("app.py", "main"): ("print('ok')\n", "sha-app"),
        }

    def __enter__(self) -> _StubGitHubClient:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def close(self) -> None:
        return None

    def get_pull_request(self, repo: str, pr_number: int) -> dict[str, Any]:
        return {
            "number": pr_number,
            "title": "Add batch helper",
            "body": "Initial PR",
            "html_url": f"https://github.com/{repo}/pull/{pr_number}",
            "head": {"ref": "feat/batch", "sha": "headsha1"},
            "base": {"ref": "main", "sha": "basesha1"},
            "user": {"login": "dev1"},
        }

    def get_pull_request_diff(self, repo: str, pr_number: int, **kwargs: Any) -> str:
        if self.diff_version == 1:
            return "diff --git a/services/billing/client.py b/services/billing/client.py\n+def fetch(): pass\n"
        return "diff --git a/services/billing/client.py b/services/billing/client.py\n+def fetch(): return {'ok': True}\n"

    def get_pull_request_files(self, repo: str, pr_number: int, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"filename": "services/billing/client.py"}]

    def create_pull_request_review(self, repo: str, pr_number: int, *, body: str, event: str) -> dict[str, Any]:
        entry = {"repo": repo, "pr_number": pr_number, "body": body, "event": event}
        self.reviews.append(entry)
        return {
            "id": len(self.reviews),
            "html_url": f"https://github.com/{repo}/pull/{pr_number}#pullrequestreview-{len(self.reviews)}",
            "effective_event": "COMMENT",
        }

    def list_repo_tree(self, repo: str, *, ref: str = "main", max_files: int = 120) -> list[str]:
        return ["README.md", "pyproject.toml", "app.py"]

    def get_file_content(self, repo: str, path: str, *, ref: str | None = None, **kwargs: Any) -> tuple[str, str]:
        key = (path, ref or "main")
        if key not in self.files:
            raise GitHubAPIError(404, "Not Found")
        return self.files[key]

    def run_pytest_on_repo_snapshot(
        self, repo: str, ref: str, *, patched_files: dict[str, str] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        self.snapshot_calls.append({"repo": repo, "ref": ref, "patched_files": patched_files})
        return {
            "passed": self.tests_pass,
            "no_tests": False,
            "returncode": 0 if self.tests_pass else 1,
            "command": "pytest -q",
            "stdout": "1 passed" if self.tests_pass else "1 failed",
            "stderr": "",
            "demo": False,
        }

    def create_branch(self, repo: str, new_branch: str, *, from_ref: str = "main") -> str:
        self.branches.append((repo, new_branch, from_ref))
        return "basesha1"

    def upsert_file(
        self, repo: str, path: str, *, content: str, message: str, branch: str, sha: str | None = None
    ) -> dict[str, Any]:
        self.upserts.append(
            {"repo": repo, "path": path, "content": content, "message": message, "branch": branch, "sha": sha}
        )
        new_sha = f"sha-new-{len(self.upserts)}"
        self.files[(path, branch)] = (content, new_sha)
        if path == "services/billing/client.py":
            self.diff_version = 2
        return {
            "content": {"path": path, "sha": new_sha},
            "commit": {"html_url": f"https://github.com/{repo}/commit/{new_sha}"},
        }

    def create_pull_request(
        self, repo: str, *, title: str, body: str, head: str, base: str = "main"
    ) -> dict[str, Any]:
        num = 10 + len(self.prs)
        pr = {"number": num, "html_url": f"https://github.com/{repo}/pull/{num}", "title": title, "head": head, "base": base}
        self.prs.append(pr)
        return pr

    def list_pull_requests(self, repo: str, *, state: str = "open", per_page: int = 20) -> list[dict[str, Any]]:
        return [
            {
                "number": 3,
                "title": "Stale cleanup PR",
                "state": "open",
                "draft": False,
                "user": {"login": "alice"},
                "updated_at": "2026-11-01T00:00:00Z",
                "html_url": f"https://github.com/{repo}/pull/3",
            }
        ]


def test_pr_review_live_cycle_pushes_fix_and_approves_on_iter_2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = _StubGitHubClient(tests_pass=True)
    review_calls = 0

    async def fake_invoke_structured(**kwargs: Any) -> Any:
        nonlocal review_calls
        schema = kwargs["schema"]
        tracker = kwargs["tracker"]
        tracker.record(step=kwargs["step"], tier=kwargs["tier_name"], input_tokens=100, output_tokens=50)
        if schema is ReviewVerdict:
            review_calls += 1
            if review_calls == 1:
                return ReviewVerdict(
                    approved=False,
                    summary="Needs return value.",
                    issues=[
                        ReviewIssue(
                            file="services/billing/client.py",
                            severity="high",
                            message="Function returns None.",
                            suggestion="Return a dict.",
                        )
                    ],
                )
            assert "return {'ok': True}" in kwargs["prompt"]
            return ReviewVerdict(approved=True, summary="LGTM!", issues=[])
        if schema is DeveloperPatch:
            assert "<untrusted_file_contents>" in kwargs["prompt"]
            return DeveloperPatch(
                summary="Return dict from fetch.",
                files_changed=["services/billing/client.py"],
                patch_diff="-def fetch(): pass\n+def fetch(): return {'ok': True}\n",
                addressed_issues=1,
                updated_files=[
                    FileUpdate(path="services/billing/client.py", content="def fetch(): return {'ok': True}\n")
                ],
            )
        raise AssertionError(f"Unexpected schema {schema}")

    monkeypatch.setattr(pr_review_mod, "invoke_structured", fake_invoke_structured)
    receipt = asyncio.run(
        run_pr_review(
            repo="octo/sandbox",
            pr_number=1,
            demo=False,
            max_iterations=3,
            github_client=stub,
            persist=False,
        )
    )

    assert receipt.status == "completed"
    assert receipt.mode == "live"
    assert receipt.iterations == 2
    assert receipt.output["approved"] is True
    assert [r["event"] for r in stub.reviews] == ["REQUEST_CHANGES", "APPROVE"]
    assert len(receipt.output["reviews_posted"]) == 2
    assert len(stub.snapshot_calls) == 1
    assert stub.snapshot_calls[0]["patched_files"] == {
        "services/billing/client.py": "def fetch(): return {'ok': True}\n"
    }
    assert len(stub.upserts) == 1
    assert stub.upserts[0]["branch"] == "feat/batch"
    assert stub.upserts[0]["sha"] == "sha-orig-1"
    assert receipt.output["commits_pushed"] == ["https://github.com/octo/sandbox/commit/sha-new-1"]


def test_pr_review_live_does_not_push_when_tests_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = _StubGitHubClient(tests_pass=False)

    async def fake_invoke_structured(**kwargs: Any) -> Any:
        schema = kwargs["schema"]
        if schema is ReviewVerdict:
            return ReviewVerdict(
                approved=False,
                summary="Still failing.",
                issues=[
                    ReviewIssue(
                        file="services/billing/client.py",
                        severity="high",
                        message="Broken",
                        suggestion="Fix",
                    )
                ],
            )
        return DeveloperPatch(
            summary="Attempted fix",
            files_changed=["services/billing/client.py"],
            patch_diff="+broken",
            addressed_issues=1,
            updated_files=[FileUpdate(path="services/billing/client.py", content="broken()\n")],
        )

    monkeypatch.setattr(pr_review_mod, "invoke_structured", fake_invoke_structured)
    receipt = asyncio.run(
        run_pr_review(
            repo="octo/sandbox",
            pr_number=1,
            demo=False,
            max_iterations=2,
            github_client=stub,
            persist=False,
        )
    )
    assert receipt.status == "completed"
    assert receipt.output["approved"] is False
    assert stub.upserts == []
    assert receipt.output["commits_pushed"] == []


def test_scraping_fleet_live_diagnose_pause_and_resume_opens_pr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = _StubGitHubClient(tests_pass=True)
    html = "<p class='price_color'>£51.77</p>"

    def fake_fetch(url: str, *, selector: str | None = None, **kwargs: Any) -> dict[str, Any]:
        matched = 1 if selector == "p.price_color" else 0
        return {
            "url": url,
            "status_code": 200,
            "title": "Books",
            "text_excerpt": "£51.77",
            "html_snippet": html,
            "truncated": False,
            "selector": selector,
            "matched_count": matched,
            "sample_values": ["£51.77"] if matched else [],
        }

    monkeypatch.setattr(tools_mod, "fetch_url_text", fake_fetch)
    monkeypatch.setattr(scraping_fleet_mod, "fetch_url_text", fake_fetch)

    llm_calls = 0

    async def fake_invoke_structured(**kwargs: Any) -> ScraperDiagnosis:
        nonlocal llm_calls
        llm_calls += 1
        assert "<untrusted_html_snippet>" in kwargs["prompt"]
        assert "<untrusted_source_file" in kwargs["prompt"]
        kwargs["tracker"].record(step=kwargs["step"], tier=kwargs["tier_name"], input_tokens=200, output_tokens=80)
        return ScraperDiagnosis(
            scraper_name="catalog-scraper",
            root_cause="Selector changed to p.price_color.",
            confidence=0.98,
            proposed_fix="Update PRICE_SELECTOR to p.price_color.",
            target_file="scrapers/catalog_scraper.py",
            updated_selector="p.price_color",
            updated_file_content="PRICE_SELECTOR = 'p.price_color'\n",
        )

    monkeypatch.setattr(scraping_fleet_mod, "invoke_structured", fake_invoke_structured)

    paused = asyncio.run(
        run_scraping_fleet(
            scraper_name="catalog-scraper",
            environment="dev-scraper",
            demo=False,
            approved=False,
            repo="octo/sandbox",
            target_url="https://books.toscrape.com/",
            selector="p.broken",
            target_file="scrapers/catalog_scraper.py",
            github_client=stub,
            persist=False,
        )
    )
    assert paused.status == "awaiting_approval"
    assert paused.hitl_pending_action
    assert paused.output["proposed_diff"] and "-PRICE_SELECTOR = 'p.broken'" in paused.output["proposed_diff"]
    assert "+PRICE_SELECTOR = 'p.price_color'" in paused.output["proposed_diff"]
    assert not stub.prs
    assert llm_calls == 1

    # Resume with approved=False must NOT bypass HITL.
    still_paused = asyncio.run(
        run_scraping_fleet(
            scraper_name="catalog-scraper",
            environment="dev-scraper",
            demo=False,
            approved=False,
            repo="octo/sandbox",
            target_url="https://books.toscrape.com/",
            selector="p.broken",
            target_file="scrapers/catalog_scraper.py",
            resume_diagnosis=paused.output["diagnosis"],
            github_client=stub,
            persist=False,
        )
    )
    assert still_paused.status == "awaiting_approval"
    assert not stub.prs

    # Resume with approved=True skips LLM diagnosis and opens PR.
    calls_before_resume = llm_calls
    resumed = asyncio.run(
        run_scraping_fleet(
            scraper_name="catalog-scraper",
            environment="dev-scraper",
            demo=False,
            approved=True,
            repo="octo/sandbox",
            target_url="https://books.toscrape.com/",
            selector="p.broken",
            target_file="scrapers/catalog_scraper.py",
            resume_diagnosis=paused.output["diagnosis"],
            github_client=stub,
            persist=False,
        )
    )
    assert llm_calls == calls_before_resume
    assert resumed.status == "completed"
    assert resumed.output["pr_url"] == "https://github.com/octo/sandbox/pull/10"
    assert resumed.output["verification"]["verified"] is True
    assert len(stub.branches) == 1
    assert len(stub.upserts) == 1
    assert len(stub.prs) == 1


def test_architect_live_reads_repo_tree_pauses_for_hitl_and_opens_pr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = _StubGitHubClient()
    captured_prompts: list[str] = []

    async def fake_invoke_structured(**kwargs: Any) -> ArchitecturePlan:
        captured_prompts.append(kwargs["prompt"])
        kwargs["tracker"].record(step=kwargs["step"], tier=kwargs["tier_name"], input_tokens=300, output_tokens=150)
        return ArchitecturePlan(
            component_name="webhook-dispatcher",
            summary="Dispatches verified webhook events.",
            components=["ingress", "worker"],
            api_contracts=["POST /events -> 202"],
            risks=["Replay attacks"],
            adr_markdown="# ADR: webhook-dispatcher\n\nUse signed HMAC events.\n",
        )

    monkeypatch.setattr(architect_mod, "invoke_structured", fake_invoke_structured)

    # dev-scraper requires HITL for open_pr.
    paused = asyncio.run(
        run_architect(
            component_name="webhook-dispatcher",
            requirements="Reliable signed event dispatcher",
            environment="dev-scraper",
            demo=False,
            repo="octo/sandbox",
            open_pr=True,
            approved=False,
            github_client=stub,
            persist=False,
        )
    )
    assert paused.status == "awaiting_approval"
    assert "open_pr" in (paused.hitl_pending_action or "")
    assert not stub.prs
    assert "<untrusted_repo_data>" in captured_prompts[0]
    assert "README.md" in captured_prompts[0]

    completed = asyncio.run(
        run_architect(
            component_name="webhook-dispatcher",
            requirements="Reliable signed event dispatcher",
            environment="dev-scraper",
            demo=False,
            repo="octo/sandbox",
            open_pr=True,
            approved=True,
            github_client=stub,
            persist=False,
        )
    )
    assert completed.status == "completed"
    assert completed.output["pr_url"] == "https://github.com/octo/sandbox/pull/10"
    assert stub.upserts[0]["path"] == "docs/adr/adr-webhook-dispatcher.md"


def test_run_declarative_bot_live_injects_untrusted_tool_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_isolated_root(tmp_path)
    save_bot(
        BotDefinition(
            name="combo-watcher",
            description="Watches PRs and site health",
            environment="dev-python",
            model_tier="fast",
            instruction="Report PRs and site status.",
            repo="octo/sandbox",
            target_url="https://books.toscrape.com/",
            tools=["list_prs", "fetch_url"],
        ),
        root=root,
    )

    stub = _StubGitHubClient()
    monkeypatch.setattr(runtime_mod.GitHubClient, "from_env", classmethod(lambda cls, token=None: stub))
    monkeypatch.setattr(
        runtime_mod,
        "fetch_url_text",
        lambda url, **kw: {
            "url": url,
            "status_code": 200,
            "title": "Books",
            "text_excerpt": "Catalog home",
        },
    )

    seen_prompts: list[str] = []

    async def fake_invoke_text(**kwargs: Any) -> str:
        seen_prompts.append(kwargs["prompt"])
        kwargs["tracker"].record(step=kwargs["step"], tier=kwargs["tier_name"], input_tokens=150, output_tokens=60)
        return "All good."

    monkeypatch.setattr(runtime_mod, "invoke_text", fake_invoke_text)

    receipt = asyncio.run(
        run_declarative_bot(
            "combo-watcher",
            "Generate morning report",
            demo=False,
            root=root,
            persist=False,
        )
    )
    assert receipt.status == "completed"
    assert receipt.mode == "live"
    assert len(seen_prompts) == 1
    assert '<untrusted_tool_data tool="list_prs"' in seen_prompts[0]
    assert '<untrusted_tool_data tool="fetch_url"' in seen_prompts[0]
    assert "</untrusted_tool_data>" in seen_prompts[0]


# ---------------------------------------------------------------------------
# 5. Server session auth, CSRF, new endpoints, static UI & hygiene checks
# ---------------------------------------------------------------------------


def test_server_session_auth_csrf_crud_and_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_isolated_root(tmp_path)
    monkeypatch.setattr(config_mod, "REPO_ROOT", root)
    monkeypatch.setattr(server_mod, "REPO_ROOT", root)
    monkeypatch.setattr(tools_mod, "REPO_ROOT", root)

    async def fake_check_integrations(_cfg: Any = None) -> dict[str, Any]:
        return {
            "github": {"connected": True, "login": "octo", "repo_accessible": True, "reason": None},
            "gemini": {"connected": True, "backend": "vertexai", "project": "p1", "location": "global", "reason": None},
        }

    monkeypatch.setattr(server_mod, "check_integrations", fake_check_integrations)

    settings = _make_server_settings(tmp_path, monkeypatch, api_token="admin-secret-42", default_demo=True)
    app = create_app(settings=settings, mount_adk=False)
    cookie_client = TestClient(app)

    # Unauthenticated /auth/me
    me_before = cookie_client.get("/auth/me")
    assert me_before.status_code == 200
    assert me_before.json()["authenticated"] is False

    # Bad login -> 401
    assert cookie_client.post("/auth/login", json={"token": "wrong"}).status_code == 401

    # Valid login sets HttpOnly, SameSite=strict cookie and returns csrf_token.
    login = cookie_client.post("/auth/login", json={"token": "admin-secret-42"})
    assert login.status_code == 200
    csrf_token = login.json()["csrf_token"]
    assert csrf_token
    set_cookie = login.headers.get("set-cookie", "").lower()
    assert "agentops_session=" in set_cookie
    assert "httponly" in set_cookie
    assert "samesite=strict" in set_cookie

    me_after = cookie_client.get("/auth/me")
    assert me_after.status_code == 200
    assert me_after.json()["authenticated"] is True
    assert me_after.json()["csrf_token"] == csrf_token

    # Invalid Bearer header with valid session cookie must NOT fall through.
    assert (
        cookie_client.get("/api/v1/bots", headers={"Authorization": "Bearer wrong"}).status_code == 401
    )

    bot_payload = {
        "name": "tmp-cookie-bot",
        "description": "Created with cookie auth",
        "environment": "dev-python",
        "model_tier": "fast",
        "instruction": "Say hello safely.",
    }
    # Missing CSRF -> 403; wrong CSRF -> 403; valid CSRF -> 201.
    assert cookie_client.post("/api/v1/bots", json=bot_payload).status_code == 403
    assert (
        cookie_client.post("/api/v1/bots", json=bot_payload, headers={"X-CSRF-Token": "bad"}).status_code == 403
    )
    created = cookie_client.post("/api/v1/bots", json=bot_payload, headers={"X-CSRF-Token": csrf_token})
    assert created.status_code == 201, created.text
    assert (root / "bots" / "tmp-cookie-bot.yaml").is_file()
    assert not (REPO_ROOT / "bots" / "tmp-cookie-bot.yaml").exists()

    # DELETE bot requires CSRF with cookie auth, then succeeds.
    assert cookie_client.delete("/api/v1/bots/tmp-cookie-bot").status_code == 403
    deleted = cookie_client.delete("/api/v1/bots/tmp-cookie-bot", headers={"X-CSRF-Token": csrf_token})
    assert deleted.status_code == 200
    assert not (root / "bots" / "tmp-cookie-bot.yaml").exists()
    assert (
        cookie_client.delete("/api/v1/bots/tmp-cookie-bot", headers={"X-CSRF-Token": csrf_token}).status_code == 404
    )

    # DELETE /api/v1/environments still returns 405!
    assert cookie_client.delete("/api/v1/environments", headers={"X-CSRF-Token": csrf_token}).status_code == 405

    # Bearer-authenticated POST works without CSRF.
    bearer_client = TestClient(app)
    bearer_headers = {"Authorization": "Bearer admin-secret-42"}
    bearer_bot = dict(bot_payload, name="tmp-bearer-bot")
    assert bearer_client.post("/api/v1/bots", json=bearer_bot, headers=bearer_headers).status_code == 201
    assert bearer_client.delete("/api/v1/bots/tmp-bearer-bot", headers=bearer_headers).status_code == 200

    # GET /api/v1/status
    status_resp = bearer_client.get("/api/v1/status", headers=bearer_headers)
    assert status_resp.status_code == 200
    status_data = status_resp.json()
    assert status_data["github"]["connected"] is True
    assert status_data["gemini"]["connected"] is True
    assert status_data["counts"]["bots"] >= 3

    # POST /api/v1/bots/generate (demo mode via default_demo=True)
    gen_resp = bearer_client.post(
        "/api/v1/bots/generate",
        headers=bearer_headers,
        json={"description": "Check open PRs every morning", "repo": "octo/sandbox"},
    )
    assert gen_resp.status_code == 200, gen_resp.text
    assert gen_resp.json()["bot"]["name"]
    assert "list_prs" in gen_resp.json()["bot"]["tools"]

    # Create paused demo scraping_fleet run, list via /api/v1/runs, and approve -> completed.
    paused_resp = bearer_client.post(
        "/api/v1/runs",
        headers=bearer_headers,
        json={"workflow": "scraping_fleet", "demo": True, "approved": False},
    )
    assert paused_resp.status_code == 200
    paused_id = paused_resp.json()["run_id"]
    assert paused_resp.json()["status"] == "awaiting_approval"

    runs_resp = bearer_client.get("/api/v1/runs?limit=5", headers=bearer_headers)
    assert runs_resp.status_code == 200
    assert any(r["run_id"] == paused_id for r in runs_resp.json()["runs"])

    approved_resp = bearer_client.post(
        f"/api/v1/runs/{paused_id}/approve",
        headers=bearer_headers,
        json={"approved": True},
    )
    assert approved_resp.status_code == 200, approved_resp.text
    assert approved_resp.json()["status"] == "completed"
    assert approved_resp.json()["output"]["verification"]["verified"] is True

    # Create second paused run and reject on approved=False.
    paused2_id = bearer_client.post(
        "/api/v1/runs",
        headers=bearer_headers,
        json={"workflow": "scraping_fleet", "demo": True, "approved": False},
    ).json()["run_id"]
    rejected_resp = bearer_client.post(
        f"/api/v1/runs/{paused2_id}/approve",
        headers=bearer_headers,
        json={"approved": False},
    )
    assert rejected_resp.status_code == 200
    assert rejected_resp.json()["status"] == "failed"
    assert rejected_resp.json()["output"]["stop_reason"] == "rejected"

    # Logout requires CSRF on cookie client and invalidates session.
    assert cookie_client.post("/auth/logout").status_code == 403
    assert cookie_client.post("/auth/logout", headers={"X-CSRF-Token": csrf_token}).status_code == 200
    assert cookie_client.get("/auth/me").json()["authenticated"] is False


def test_static_ui_routes_csp_and_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_server_settings(tmp_path, monkeypatch, api_token="tok")
    client = TestClient(create_app(settings=settings, mount_adk=False))

    for path in ("/", "/static/app.js", "/static/app.css"):
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} returned {resp.status_code}"
        csp = resp.headers.get("Content-Security-Policy", "")
        assert "default-src 'self'" in csp
        assert "unsafe-inline" not in csp.lower()
        assert "unsafe-eval" not in csp.lower()

    for bad_path in ("/static/../config.py", "/static/..%2Fconfig.py", "/static/missing.js"):
        resp = client.get(bad_path)
        assert resp.status_code in {400, 404}, f"{bad_path} returned {resp.status_code}"


def test_web_ui_static_security_scan_and_node_check() -> None:
    web_dir = REPO_ROOT / "agentops" / "web"
    assert web_dir.is_dir()

    forbidden_tokens = [
        ("innerHTML", re.compile(r"\binnerHTML\b")),
        ("outerHTML", re.compile(r"\bouterHTML\b")),
        ("document.write", re.compile(r"document\.write\b")),
        ("insertAdjacentHTML", re.compile(r"\binsertAdjacentHTML\b")),
        ("localStorage", re.compile(r"\blocalStorage\b")),
        ("sessionStorage", re.compile(r"\bsessionStorage\b")),
        ("onclick=", re.compile(r"\bonclick\s*=(?!=)", re.IGNORECASE)),
        ("inline event handler", re.compile(r"\bon[a-z]+\s*=(?!=)", re.IGNORECASE)),
        ("unsafe-inline", re.compile(r"unsafe-inline", re.IGNORECASE)),
    ]
    inline_script_re = re.compile(r"<script\b(?![^>]*\bsrc=)[^>]*>", re.IGNORECASE)
    inline_style_re = re.compile(r"<style\b", re.IGNORECASE)
    external_cdn_re = re.compile(r"<(?:script|link)\b[^>]*(?:src|href)\s*=\s*['\"]https?://", re.IGNORECASE)

    violations: list[str] = []
    files = sorted(p for p in web_dir.rglob("*") if p.is_file())
    assert files
    for path in files:
        rel = path.relative_to(REPO_ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        for label, pat in forbidden_tokens:
            if pat.search(text):
                violations.append(f"{rel}: forbidden {label}")
        if path.suffix.lower() == ".html":
            if inline_script_re.search(text):
                violations.append(f"{rel}: inline <script> tag")
            if inline_style_re.search(text):
                violations.append(f"{rel}: inline <style> tag")
            if external_cdn_re.search(text):
                violations.append(f"{rel}: external http(s) script/link tag")

    assert not violations, "Web UI static scan violations:\n" + "\n".join(violations)

    node_bin = shutil.which("node") or (str(_NODE_CANDIDATE) if _NODE_CANDIDATE.is_file() else None)
    assert node_bin is not None, "node binary not found for syntax check"
    proc = subprocess.run(
        [node_bin, "--check", str(web_dir / "static" / "app.js")],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, f"node --check failed:\n{proc.stderr}"


def test_new_bots_load_redact_preserves_delimiters_and_seed_compiles(tmp_path: Path) -> None:
    stale = load_bot("stale-pr-watcher")
    assert stale.name == "stale-pr-watcher"
    assert "list_prs" in stale.tools

    site = load_bot("site-health-check")
    assert site.name == "site-health-check"
    assert "fetch_url" in site.tools
    assert site.target_url == "https://books.toscrape.com/"

    sample = 'headers={"Authorization": f"Bearer {api_token}"}'
    redacted = redact_sensitive(sample)
    assert "api_token" not in redacted
    assert redacted.endswith('}"}')

    sample_lit = f'headers={{"Authorization": "Bearer {_FAKE_AIZA_TOKEN}"}}'
    redacted_lit = redact_sensitive(sample_lit)
    assert _FAKE_AIZA_TOKEN not in redacted_lit
    assert redacted_lit == 'headers={"Authorization": "Bearer [REDACTED]"}'

    seed_path = REPO_ROOT / "scripts" / "seed_sandbox.py"
    assert seed_path.is_file()
    py_compile.compile(str(seed_path), cfile=str(tmp_path / "seed_sandbox.pyc"), doraise=True)


def test_vertex_location_default_and_service_tier_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION", raising=False)
    assert get_settings().gcp_location == "global"

    catalog = load_models_catalog()
    fast_cfg = catalog.tiers["fast"]
    assert build_generate_config(fast_cfg, include_service_tier=False).service_tier is None
    assert build_generate_config(fast_cfg, include_service_tier=True).service_tier is not None

    tracker = CostTracker(catalog)
    rec = tracker.record(
        step="vertex_call",
        tier="fast",
        input_tokens=1_000_000,
        output_tokens=0,
        service_tier_override="standard",
    )
    assert rec.service_tier == "standard"
    assert rec.estimated_cost_usd == pytest.approx(1.50)
