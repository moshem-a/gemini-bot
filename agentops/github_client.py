"""Synchronous, strictly validated GitHub REST API v3 client."""

from __future__ import annotations

import base64
import io
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import quote, urljoin, urlparse

import httpx

from agentops.config import resolve_within
from agentops.cost import redact_sensitive

_REPO_RE = re.compile(r"\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_WORKFLOW_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.ya?ml\Z")
_REF_RE = re.compile(r"\A[A-Za-z0-9._/-]{1,128}\Z")
_HEX_SHA_RE = re.compile(r"\A[0-9a-f]{40}\Z")
_SKIP_TREE_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules"})
_VALID_PR_STATES = frozenset({"open", "closed", "all"})
_VALID_REVIEW_EVENTS = frozenset({"COMMENT", "APPROVE", "REQUEST_CHANGES"})
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_MAX_TARBALL_BYTES = 20 * 1024 * 1024
_MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
_MAX_REDIRECTS = 5

_SECRET_ENV_KEYS = frozenset(
    {
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "AGENTOPS_API_TOKEN",
        "GITHUB_WEBHOOK_SECRET",
        "GITHUB_MCP_TOKEN",
        "GOOGLE_APPLICATION_CREDENTIALS",
    }
)


class GitHubAPIError(RuntimeError):
    """Error raised when a GitHub REST API call fails (never embeds bearer tokens)."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = int(status_code)
        self.message = str(message)
        super().__init__(f"GitHub API error ({self.status_code}): {self.message}")


def get_secret_stripped_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of `os.environ` with sensitive credentials removed."""
    env = {k: v for k, v in os.environ.items() if k not in _SECRET_ENV_KEYS}
    if extra:
        env.update(extra)
    return env


def _is_sensitive_filename(name: str) -> bool:
    lowered = name.lower()
    return (
        lowered == ".env"
        or lowered.startswith(".env.")
        or lowered.endswith(".pem")
        or lowered.endswith(".key")
        or lowered.startswith("id_rsa")
    )


def _validate_repo(repo: str) -> str:
    """Validate a GitHub `owner/name` repository slug."""
    if not isinstance(repo, str) or not _REPO_RE.match(repo):
        raise ValueError(f"Invalid GitHub repository slug: {repo!r}")
    owner, name = repo.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise ValueError(f"Invalid GitHub repository slug: {repo!r}")
    return repo


def _validate_ref(ref: str) -> str:
    """Validate a Git branch, tag, or commit reference."""
    if (
        not isinstance(ref, str)
        or not _REF_RE.match(ref)
        or ".." in ref
        or ref.startswith("/")
        or ref.endswith("/")
        or "//" in ref
    ):
        raise ValueError(f"Invalid Git reference: {ref!r}")
    return ref


def _validate_repo_path(path: str) -> str:
    """Validate a relative repository file path and reject traversal or sensitive files."""
    if (
        not isinstance(path, str)
        or not path
        or path.startswith("/")
        or "\\" in path
        or "\x00" in path
    ):
        raise ValueError(f"Invalid repository path: {path!r}")
    parts = path.split("/")
    for part in parts:
        if not part or part in {".", ".."}:
            raise ValueError(f"Invalid repository path: {path!r}")
        if _is_sensitive_filename(part):
            raise ValueError(f"Access to sensitive repository path {path!r} is blocked")
    return path


def _validate_pr_number(pr_number: int) -> int:
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        raise ValueError("pr_number must be a positive integer")
    return pr_number


def _extract_error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except Exception:
        payload = None
    if isinstance(payload, dict):
        msg = str(payload.get("message") or "").strip()
        errs = payload.get("errors")
        if isinstance(errs, list) and errs:
            details: list[str] = []
            for item in errs[:3]:
                if isinstance(item, dict):
                    details.append(str(item.get("message") or item.get("code") or item))
                else:
                    details.append(str(item))
            suffix = "; ".join(d for d in details if d)
            if suffix:
                return f"{msg}: {suffix}" if msg else suffix
        if msg:
            return msg
    text = (response.text or "").strip()
    return text if text else f"HTTP {response.status_code}"


class GitHubClient:
    """Sync `httpx` client for the GitHub REST API v3."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = "https://api.github.com",
        timeout: float = 20.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not isinstance(token, str) or not token.strip():
            raise ValueError("GitHub token must be a non-empty string")
        clean_base = str(base_url).rstrip("/")
        parsed = urlparse(clean_base)
        if transport is None:
            if parsed.scheme != "https" or not parsed.netloc:
                raise ValueError("GitHub base_url must use https://")
        elif parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("GitHub base_url must use http:// or https://")

        self._token = token.strip()
        self._base_url = clean_base
        self._base_origin = (parsed.scheme, parsed.netloc)
        self._timeout = float(timeout)
        self._transport = transport
        self._headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agentops-automations/0.2",
        }
        self._client = httpx.Client(
            base_url=self._base_url,
            headers=self._headers,
            timeout=self._timeout,
            transport=self._transport,
            follow_redirects=False,
        )

    def __repr__(self) -> str:
        return f"GitHubClient(base_url={self._base_url!r})"

    @classmethod
    def from_env(cls, token: str | None = None) -> GitHubClient:
        """Construct a client from an explicit token or `GITHUB_TOKEN` / `GH_TOKEN`."""
        raw = token if token is not None else (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"))
        if not raw or not str(raw).strip():
            raise RuntimeError(
                "GITHUB_TOKEN is not set. Add it to .env or environment variables."
            )
        return cls(str(raw).strip())

    def close(self) -> None:
        """Close the underlying HTTP client."""
        self._client.close()

    def __enter__(self) -> GitHubClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _sanitize(self, text: str) -> str:
        cleaned = str(text)
        if self._token:
            cleaned = cleaned.replace(self._token, "[REDACTED]")
            encoded = quote(self._token, safe="")
            if encoded and encoded != self._token:
                cleaned = cleaned.replace(encoded, "[REDACTED]")
        cleaned = str(redact_sensitive(cleaned))
        return cleaned[:500]

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        try:
            response = self._client.request(
                method,
                path,
                params=params,
                json=json_body,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise GitHubAPIError(0, self._sanitize(f"{type(exc).__name__}: {exc}")) from None

        if response.status_code >= 400:
            raise GitHubAPIError(
                response.status_code,
                self._sanitize(_extract_error_message(response)),
            )

        if response.status_code == 204 or not response.content:
            return {}
        return response.json()

    def get_authenticated_user(self) -> dict[str, Any]:
        """Return metadata for the authenticated GitHub user."""
        data = self._request("GET", "/user")
        if not isinstance(data, dict):
            raise GitHubAPIError(500, "Unexpected response from /user")
        return data

    def get_repo(self, repo: str) -> dict[str, Any]:
        """Return metadata for `owner/repo`."""
        clean_repo = _validate_repo(repo)
        data = self._request("GET", f"/repos/{clean_repo}")
        if not isinstance(data, dict):
            raise GitHubAPIError(500, "Unexpected response from /repos")
        return data

    def list_pull_requests(
        self,
        repo: str,
        *,
        state: str = "open",
        per_page: int = 20,
    ) -> list[dict[str, Any]]:
        """List pull requests for `repo` filtered by `state`."""
        clean_repo = _validate_repo(repo)
        if state not in _VALID_PR_STATES:
            raise ValueError(f"Invalid PR state {state!r}; expected one of open, closed, all")
        limit = max(1, min(100, int(per_page)))
        data = self._request(
            "GET",
            f"/repos/{clean_repo}/pulls",
            params={"state": state, "per_page": limit},
        )
        if not isinstance(data, list):
            raise GitHubAPIError(500, "Unexpected response listing pull requests")
        return [item for item in data if isinstance(item, dict)]

    def get_pull_request(self, repo: str, pr_number: int) -> dict[str, Any]:
        """Fetch pull request metadata."""
        clean_repo = _validate_repo(repo)
        num = _validate_pr_number(pr_number)
        data = self._request("GET", f"/repos/{clean_repo}/pulls/{num}")
        if not isinstance(data, dict):
            raise GitHubAPIError(500, "Unexpected response fetching pull request")
        return data

    def get_pull_request_diff(
        self,
        repo: str,
        pr_number: int,
        *,
        max_bytes: int = 262_144,
    ) -> str:
        """Fetch the unified diff of a pull request, capped at `max_bytes`."""
        clean_repo = _validate_repo(repo)
        num = _validate_pr_number(pr_number)
        limit = max(1, int(max_bytes))
        try:
            with self._client.stream(
                "GET",
                f"/repos/{clean_repo}/pulls/{num}",
                headers={"Accept": "application/vnd.github.v3.diff"},
            ) as response:
                if response.status_code >= 400:
                    response.read()
                    raise GitHubAPIError(
                        response.status_code,
                        self._sanitize(_extract_error_message(response)),
                    )
                chunks: list[bytes] = []
                collected = 0
                truncated = False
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
        except httpx.HTTPError as exc:
            raise GitHubAPIError(0, self._sanitize(f"{type(exc).__name__}: {exc}")) from None

        raw = b"".join(chunks)[:limit]
        text = raw.decode("utf-8", errors="replace")
        if truncated:
            text += "\n... [diff truncated]"
        return text

    def get_pull_request_files(
        self,
        repo: str,
        pr_number: int,
        *,
        per_page: int = 50,
    ) -> list[dict[str, Any]]:
        """List files modified in a pull request."""
        clean_repo = _validate_repo(repo)
        num = _validate_pr_number(pr_number)
        limit = max(1, min(100, int(per_page)))
        data = self._request(
            "GET",
            f"/repos/{clean_repo}/pulls/{num}/files",
            params={"per_page": limit},
        )
        if not isinstance(data, list):
            raise GitHubAPIError(500, "Unexpected response listing PR files")
        return [item for item in data if isinstance(item, dict)]

    def create_pull_request_review(
        self,
        repo: str,
        pr_number: int,
        *,
        body: str,
        event: Literal["COMMENT", "APPROVE", "REQUEST_CHANGES"] = "COMMENT",
    ) -> dict[str, Any]:
        """Submit a PR review, automatically falling back to `COMMENT` on 422 self-review errors."""
        clean_repo = _validate_repo(repo)
        num = _validate_pr_number(pr_number)
        if event not in _VALID_REVIEW_EVENTS:
            raise ValueError(f"Invalid review event {event!r}")
        endpoint = f"/repos/{clean_repo}/pulls/{num}/reviews"
        try:
            result = self._request(
                "POST",
                endpoint,
                json_body={"body": body, "event": event},
            )
            if not isinstance(result, dict):
                result = {"raw": result}
            result["effective_event"] = event
            return result
        except GitHubAPIError as exc:
            if exc.status_code == 422 and event in {"APPROVE", "REQUEST_CHANGES"}:
                fallback_body = (
                    f"**[Verdict: {event} — posted as COMMENT because GitHub disallows "
                    f"self-review verdicts]**\n\n{body}"
                )
                fallback = self._request(
                    "POST",
                    endpoint,
                    json_body={"body": fallback_body, "event": "COMMENT"},
                )
                if not isinstance(fallback, dict):
                    fallback = {"raw": fallback}
                fallback["effective_event"] = "COMMENT"
                return fallback
            raise

    def list_repo_tree(
        self,
        repo: str,
        *,
        ref: str = "main",
        max_files: int = 120,
    ) -> list[str]:
        """Return sorted blob paths in `repo` at `ref`, skipping ignored and sensitive entries."""
        clean_repo = _validate_repo(repo)
        clean_ref = _validate_ref(ref)
        limit = max(0, int(max_files))
        if limit == 0:
            return []
        data = self._request(
            "GET",
            f"/repos/{clean_repo}/git/trees/{quote(clean_ref, safe='/')}",
            params={"recursive": "1"},
        )
        entries = data.get("tree") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return []

        paths: list[str] = []
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("type") != "blob":
                continue
            raw_path = entry.get("path")
            if not isinstance(raw_path, str):
                continue
            parts = raw_path.split("/")
            if any(part in _SKIP_TREE_DIRS for part in parts):
                continue
            try:
                clean_path = _validate_repo_path(raw_path)
            except ValueError:
                continue
            paths.append(clean_path)

        return sorted(set(paths))[:limit]

    def get_file_content(
        self,
        repo: str,
        path: str,
        *,
        ref: str | None = None,
        max_bytes: int = 131_072,
    ) -> tuple[str, str]:
        """Fetch and base64-decode a repository file, returning `(text, sha)`."""
        clean_repo = _validate_repo(repo)
        clean_path = _validate_repo_path(path)
        params: dict[str, str] | None = None
        if ref is not None:
            params = {"ref": _validate_ref(ref)}
        limit = max(1, int(max_bytes))

        data = self._request(
            "GET",
            f"/repos/{clean_repo}/contents/{quote(clean_path, safe='/')}",
            params=params,
        )
        if not isinstance(data, dict) or data.get("type") != "file":
            raise ValueError(f"Repository path {clean_path!r} is not a regular file")
        size = data.get("size")
        if isinstance(size, int) and size > limit:
            raise ValueError(f"File {clean_path!r} exceeds maximum size ({size} > {limit} bytes)")

        encoding = data.get("encoding", "base64")
        raw_content = data.get("content")
        if raw_content is None:
            raise ValueError(f"File {clean_path!r} has no inline content (may be too large)")
        if encoding != "base64":
            raise ValueError(f"Unsupported file encoding {encoding!r} for {clean_path!r}")

        decoded = base64.b64decode(str(raw_content), validate=False)
        if len(decoded) > limit:
            raise ValueError(
                f"File {clean_path!r} exceeds maximum size ({len(decoded)} > {limit} bytes)"
            )
        return decoded.decode("utf-8", errors="replace"), str(data.get("sha") or "")

    def get_branch_sha(self, repo: str, branch: str) -> str:
        """Return the HEAD commit SHA of `branch`."""
        clean_repo = _validate_repo(repo)
        clean_branch = _validate_ref(branch)
        data = self._request(
            "GET",
            f"/repos/{clean_repo}/git/ref/heads/{quote(clean_branch, safe='/')}",
        )
        obj = data.get("object") if isinstance(data, dict) else None
        sha = obj.get("sha") if isinstance(obj, dict) else None
        if not isinstance(sha, str) or not sha:
            raise GitHubAPIError(500, f"Missing commit SHA for branch {clean_branch!r}")
        return sha

    def create_branch(self, repo: str, new_branch: str, *, from_ref: str = "main") -> str:
        """Create `new_branch` pointing at `from_ref` and return the base commit SHA."""
        clean_repo = _validate_repo(repo)
        clean_new = _validate_ref(new_branch)
        clean_from = _validate_ref(from_ref)
        base_sha = (
            clean_from
            if _HEX_SHA_RE.match(clean_from)
            else self.get_branch_sha(clean_repo, clean_from)
        )
        self._request(
            "POST",
            f"/repos/{clean_repo}/git/refs",
            json_body={"ref": f"refs/heads/{clean_new}", "sha": base_sha},
        )
        return base_sha

    def upsert_file(
        self,
        repo: str,
        path: str,
        *,
        content: str,
        message: str,
        branch: str,
        sha: str | None = None,
    ) -> dict[str, Any]:
        """Create or update a UTF-8 file on `branch` via the GitHub Contents API."""
        clean_repo = _validate_repo(repo)
        clean_path = _validate_repo_path(path)
        clean_branch = _validate_ref(branch)
        if not isinstance(message, str) or not message.strip():
            raise ValueError("Commit message must be non-empty")

        payload: dict[str, Any] = {
            "message": message.strip(),
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "branch": clean_branch,
        }
        if sha:
            payload["sha"] = str(sha)

        data = self._request(
            "PUT",
            f"/repos/{clean_repo}/contents/{quote(clean_path, safe='/')}",
            json_body=payload,
        )
        return data if isinstance(data, dict) else {"raw": data}

    def create_pull_request(
        self,
        repo: str,
        *,
        title: str,
        body: str,
        head: str,
        base: str = "main",
    ) -> dict[str, Any]:
        """Open a pull request from `head` into `base`."""
        clean_repo = _validate_repo(repo)
        clean_head = _validate_ref(head)
        clean_base = _validate_ref(base)
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Pull request title must be non-empty")
        data = self._request(
            "POST",
            f"/repos/{clean_repo}/pulls",
            json_body={
                "title": title.strip(),
                "body": body,
                "head": clean_head,
                "base": clean_base,
            },
        )
        return data if isinstance(data, dict) else {"raw": data}

    def create_issue(
        self,
        repo: str,
        *,
        title: str,
        body: str,
        labels: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a GitHub issue on `repo`."""
        clean_repo = _validate_repo(repo)
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Issue title must be non-empty")
        payload: dict[str, Any] = {"title": title.strip(), "body": body}
        if labels:
            payload["labels"] = [str(label) for label in labels]
        data = self._request("POST", f"/repos/{clean_repo}/issues", json_body=payload)
        return data if isinstance(data, dict) else {"raw": data}

    def list_issues(
        self,
        repo: str,
        *,
        state: str = "open",
        labels: list[str] | None = None,
        per_page: int = 20,
    ) -> list[dict[str, Any]]:
        """List non-PR issues for `repo` filtered by `state` and optional `labels`."""
        clean_repo = _validate_repo(repo)
        if state not in _VALID_PR_STATES:
            raise ValueError(f"Invalid issue state {state!r}")
        limit = max(1, min(100, int(per_page)))
        params: dict[str, Any] = {"state": state, "per_page": limit}
        if labels:
            params["labels"] = ",".join(str(lb).strip() for lb in labels if str(lb).strip())
        data = self._request("GET", f"/repos/{clean_repo}/issues", params=params)
        if not isinstance(data, list):
            raise GitHubAPIError(500, "Unexpected response listing issues")
        return [
            item
            for item in data
            if isinstance(item, dict) and "pull_request" not in item
        ]

    def comment_on_issue_or_pr(
        self, repo: str, issue_number: int, *, body: str
    ) -> dict[str, Any]:
        """Post an issue/PR comment on `repo`."""
        clean_repo = _validate_repo(repo)
        num = _validate_pr_number(issue_number)
        if not isinstance(body, str) or not body.strip():
            raise ValueError("Comment body must be non-empty")
        data = self._request(
            "POST",
            f"/repos/{clean_repo}/issues/{num}/comments",
            json_body={"body": body.strip()[:65_000]},
        )
        return data if isinstance(data, dict) else {"raw": data}

    def list_workflow_runs(
        self,
        repo: str,
        *,
        status: str | None = None,
        branch: str | None = None,
        per_page: int = 15,
    ) -> list[dict[str, Any]]:
        """List recent GitHub Actions workflow runs for `repo`."""
        clean_repo = _validate_repo(repo)
        limit = max(1, min(50, int(per_page)))
        params: dict[str, Any] = {"per_page": limit}
        if status and status.strip():
            params["status"] = status.strip()
        if branch and branch.strip():
            params["branch"] = _validate_ref(branch.strip())
        data = self._request("GET", f"/repos/{clean_repo}/actions/runs", params=params)
        runs = data.get("workflow_runs") if isinstance(data, dict) else None
        if not isinstance(runs, list):
            return []
        return [item for item in runs if isinstance(item, dict)]

    def list_workflow_run_jobs(self, repo: str, run_id: int) -> list[dict[str, Any]]:
        """List jobs (and failing steps) for a specific GitHub Actions workflow run."""
        clean_repo = _validate_repo(repo)
        num = _validate_pr_number(run_id)
        data = self._request(
            "GET",
            f"/repos/{clean_repo}/actions/runs/{num}/jobs",
            params={"per_page": 50},
        )
        jobs = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(jobs, list):
            return []
        return [item for item in jobs if isinstance(item, dict)]

    def dispatch_workflow(
        self,
        repo: str,
        workflow_id: str,
        *,
        ref: str = "main",
        inputs: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Trigger a GitHub Actions `workflow_dispatch` event on an allow-listed `.yml`/`.yaml` file."""
        clean_repo = _validate_repo(repo)
        clean_wf = str(workflow_id or "").strip()
        if not _WORKFLOW_ID_RE.match(clean_wf) or ".." in clean_wf:
            raise ValueError(f"Invalid workflow filename: {workflow_id!r}")
        clean_ref = _validate_ref(ref)
        payload: dict[str, Any] = {"ref": clean_ref}
        if inputs:
            payload["inputs"] = {str(k)[:64]: str(v)[:500] for k, v in list(inputs.items())[:10]}
        self._request(
            "POST",
            f"/repos/{clean_repo}/actions/workflows/{quote(clean_wf, safe='')}/dispatches",
            json_body=payload,
        )
        return {"dispatched": True, "repo": clean_repo, "workflow": clean_wf, "ref": clean_ref}

    def _download_tarball(self, repo: str, ref: str) -> bytes:
        """Download a repository tarball, following redirects strictly to `https://` URLs."""
        current_url = f"{self._base_url}/repos/{repo}/tarball/{quote(ref, safe='/')}"
        redirects = 0

        while True:
            parsed = urlparse(current_url)
            same_origin = (parsed.scheme, parsed.netloc) == self._base_origin
            try:
                if same_origin:
                    ctx_client: httpx.Client | None = None
                    client = self._client
                else:
                    ctx_client = httpx.Client(
                        headers={"User-Agent": "agentops-automations/0.2"},
                        timeout=self._timeout,
                        transport=self._transport,
                        follow_redirects=False,
                    )
                    client = ctx_client

                try:
                    with client.stream("GET", current_url) as response:
                        if response.status_code in _REDIRECT_STATUS_CODES:
                            location = response.headers.get("location")
                            if not location:
                                raise GitHubAPIError(
                                    response.status_code,
                                    "Redirect response missing Location header",
                                )
                            if redirects >= _MAX_REDIRECTS:
                                raise ValueError("Too many redirects downloading tarball")
                            next_url = urljoin(current_url, location)
                            next_parsed = urlparse(next_url)
                            if next_parsed.scheme != "https" or not next_parsed.netloc:
                                raise ValueError(
                                    "Tarball redirect blocked: only https:// URLs are allowed"
                                )
                            current_url = next_url
                            redirects += 1
                            continue

                        if response.status_code >= 400:
                            response.read()
                            raise GitHubAPIError(
                                response.status_code,
                                self._sanitize(_extract_error_message(response)),
                            )

                        buf = io.BytesIO()
                        total = 0
                        for chunk in response.iter_bytes():
                            if not chunk:
                                continue
                            total += len(chunk)
                            if total > _MAX_TARBALL_BYTES:
                                raise ValueError(
                                    f"Repository tarball exceeds {_MAX_TARBALL_BYTES} byte limit"
                                )
                            buf.write(chunk)
                        return buf.getvalue()
                finally:
                    if ctx_client is not None:
                        ctx_client.close()
            except httpx.HTTPError as exc:
                raise GitHubAPIError(0, self._sanitize(f"{type(exc).__name__}: {exc}")) from None

    @staticmethod
    def _safe_extract_tarball(tar_bytes: bytes, dest_root: Path) -> Path:
        """Safely extract regular files and directories from a tarball into `dest_root`."""
        root_resolved = dest_root.resolve()
        total_uncompressed = 0

        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
            for member in tf.getmembers():
                raw_name = member.name
                if (
                    not raw_name
                    or raw_name.startswith("/")
                    or "\\" in raw_name
                    or "\x00" in raw_name
                ):
                    raise ValueError(f"Tarball contains unsafe path: {raw_name!r}")

                posix = PurePosixPath(raw_name)
                if posix.is_absolute() or ".." in posix.parts:
                    raise ValueError(f"Tarball contains path traversal: {raw_name!r}")

                if member.issym() or member.islnk():
                    raise ValueError(f"Tarball contains forbidden link member: {raw_name!r}")
                if not (member.isfile() or member.isdir()):
                    raise ValueError(
                        f"Tarball contains unsupported member type: {raw_name!r}"
                    )

                clean_parts = [part for part in posix.parts if part not in {"", "."}]
                if not clean_parts:
                    continue

                rel = Path(*clean_parts)
                target = (root_resolved / rel).resolve()
                if not target.is_relative_to(root_resolved):
                    raise ValueError(f"Tarball entry escapes target directory: {raw_name!r}")

                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                if member.size < 0 or total_uncompressed + member.size > _MAX_UNCOMPRESSED_BYTES:
                    raise ValueError(
                        f"Tarball uncompressed size exceeds {_MAX_UNCOMPRESSED_BYTES} byte limit"
                    )

                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise ValueError(f"Unable to read tarball member: {raw_name!r}")
                with extracted, target.open("wb") as out:
                    while True:
                        chunk = extracted.read(65_536)
                        if not chunk:
                            break
                        total_uncompressed += len(chunk)
                        if total_uncompressed > _MAX_UNCOMPRESSED_BYTES:
                            raise ValueError(
                                f"Tarball uncompressed size exceeds {_MAX_UNCOMPRESSED_BYTES} byte limit"
                            )
                        out.write(chunk)

        entries = [p for p in root_resolved.iterdir() if not p.name.startswith("._")]
        if len(entries) == 1 and entries[0].is_dir():
            return entries[0]
        return root_resolved

    def run_pytest_on_repo_snapshot(
        self,
        repo: str,
        ref: str,
        *,
        patched_files: dict[str, str] | None = None,
        timeout: int = 60,
        check_commands: list[str] | None = None,
    ) -> dict[str, Any]:
        """Download a snapshot tarball, apply optional patches, and run pytest in a sanitized env."""
        clean_repo = _validate_repo(repo)
        clean_ref = _validate_ref(ref)
        tar_bytes = self._download_tarball(clean_repo, clean_ref)

        with tempfile.TemporaryDirectory(prefix="agentops-snap-") as tmpdir:
            extract_root = Path(tmpdir) / "snapshot"
            extract_root.mkdir(parents=True, exist_ok=True)
            repo_dir = self._safe_extract_tarball(tar_bytes, extract_root)

            for rel_path, content in (patched_files or {}).items():
                clean_rel = _validate_repo_path(rel_path)
                target = resolve_within(repo_dir, clean_rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")

            sanitized_env = get_secret_stripped_env(
                {
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONPATH": str(repo_dir),
                }
            )
            cmd = [sys.executable, "-m", "pytest", "-q"]
            try:
                completed = subprocess.run(
                    cmd,
                    shell=False,
                    timeout=timeout,
                    cwd=repo_dir,
                    env=sanitized_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return {
                    "passed": False,
                    "no_tests": False,
                    "returncode": -1,
                    "command": "pytest -q",
                    "stdout": "",
                    "stderr": f"Test command timed out after {timeout} seconds.",
                    "demo": False,
                }

        rc = int(completed.returncode)
        extra_checks: dict[str, Any] = {}
        lint_ok = True
        requested_cmds = [c for c in (check_commands or []) if c in {"pytest", "ruff"}]
        if "ruff" in requested_cmds:
            import shutil as _shutil

            ruff_bin = _shutil.which("ruff")
            if ruff_bin:
                # Re-run ruff inside a fresh extraction only if tests weren't skipped by timeout.
                with tempfile.TemporaryDirectory(prefix="agentops-ruff-") as rtmp:
                    rroot = Path(rtmp) / "snapshot"
                    rroot.mkdir(parents=True, exist_ok=True)
                    rdir = self._safe_extract_tarball(tar_bytes, rroot)
                    for rel_path, content in (patched_files or {}).items():
                        clean_rel = _validate_repo_path(rel_path)
                        target = resolve_within(rdir, clean_rel)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(content, encoding="utf-8")
                    try:
                        rproc = subprocess.run(
                            [ruff_bin, "check", "."],
                            shell=False,
                            timeout=min(30, timeout),
                            cwd=rdir,
                            env=sanitized_env,
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        lint_ok = rproc.returncode == 0
                        extra_checks["ruff"] = {
                            "passed": lint_ok,
                            "returncode": int(rproc.returncode),
                            "stdout": rproc.stdout[-4000:],
                        }
                    except subprocess.TimeoutExpired:
                        lint_ok = False
                        extra_checks["ruff"] = {"passed": False, "returncode": -1, "stderr": "ruff timed out"}
            else:
                extra_checks["ruff"] = {"skipped": True, "reason": "ruff not installed in snapshot runtime"}

        result: dict[str, Any] = {
            "passed": (rc == 0) and lint_ok,
            "no_tests": (rc == 5) and lint_ok,
            "returncode": rc,
            "command": "pytest -q" + (" && ruff check ." if "ruff" in requested_cmds else ""),
            "stdout": completed.stdout[-8000:],
            "stderr": completed.stderr[-8000:],
            "demo": False,
        }
        if extra_checks:
            result["extra_checks"] = extra_checks
        return result
