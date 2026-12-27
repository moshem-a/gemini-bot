"""FastAPI control plane, session auth, static web UI, and webhook server for AgentOps."""

from __future__ import annotations

from collections import OrderedDict, deque
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from google.adk.cli.fast_api import get_fast_api_app
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agentops.cli import _GCP_ID_RE, _build_deploy_command
from agentops.config import (
    REPO_ROOT,
    AppSettings,
    delete_bot,
    get_settings,
    list_bots,
    list_environments,
    load_dotenv_if_enabled,
    load_environment,
    load_models_catalog,
    resolve_within,
    save_bot,
    save_environment,
    validate_safe_name,
)
from agentops.cost import (
    CostTracker,
    append_run_receipt,
    get_run_receipt,
    load_run_receipts,
    log_json,
    redact_sensitive,
    summarize_receipts,
)
from agentops.github_client import GitHubAPIError
from agentops.runtime import (
    check_integrations,
    generate_bot_definition,
    make_run_receipt,
    run_declarative_bot,
    utc_now_iso,
)
from agentops.schemas import (
    ApproveRunRequest,
    BotDefinition,
    BotGenerateRequest,
    EnvironmentProfile,
    RunReceipt,
    RunRequest,
)
from agentops.tools import render_env_dockerfile
from agentops.workflows import (
    run_architect,
    run_pr_review,
    run_scraping_fleet,
)

WEB_DIR = Path(__file__).resolve().parent / "web"
ALLOWED_STATIC_FILES: dict[str, str] = {
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
}

SESSION_COOKIE_NAME = "agentops_session"
SESSION_TTL_SECONDS = 28800  # 8 hours
SESSION_MAX_ENTRIES = 1024

MAX_BODY_BYTES = 1_048_576  # 1 MiB
ALLOWED_METHODS = frozenset({"GET", "POST", "OPTIONS", "DELETE"})
DEFAULT_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
    "frame-ancestors 'none'; base-uri 'self'"
)
SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

_REPO_RE = re.compile(r"\A[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\Z")
_REF_RE = re.compile(r"\A[A-Za-z0-9._/-]{1,128}\Z")
_BOT_DELETE_PATH_RE = re.compile(r"\A/api/v1/bots/[^/]+\Z")
_PR_TRIGGER_ACTIONS = frozenset({"opened", "synchronize", "reopened"})
_EVENT_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]")


class _LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(max_length=512)


def verify_github_signature(
    body: bytes, signature_header: str | None, secret: str
) -> bool:
    """Verify a GitHub HMAC-SHA256 webhook signature in constant time."""
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    provided = signature_header.removeprefix("sha256=")
    return hmac.compare_digest(expected, provided)


# TODO(security): replace with distributed Redis/Cloud Armor rate limiter for multi-instance Cloud Run.
class InMemoryRateLimiter:
    """Sliding-window in-memory rate limiter with bounded key cardinality."""

    def __init__(
        self, max_requests: int, window_seconds: int = 60, max_keys: int = 4096
    ) -> None:
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        if max_keys <= 0:
            raise ValueError("max_keys must be positive")
        self.max_requests = int(max_requests)
        self.window_seconds = int(window_seconds)
        self.max_keys = int(max_keys)
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def allow(self, key: str, now: float | None = None) -> bool:
        """Return True if a request for ``key`` is within the rate limit."""
        if self.max_requests <= 0:
            return False
        current = time.monotonic() if now is None else float(now)
        cutoff = current - self.window_seconds

        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is not None:
                while bucket and bucket[0] <= cutoff:
                    bucket.popleft()
                self._buckets.move_to_end(key)
            else:
                while len(self._buckets) >= self.max_keys:
                    self._buckets.popitem(last=False)
                bucket = deque()
                self._buckets[key] = bucket

            if len(bucket) >= self.max_requests:
                return False
            bucket.append(current)
            return True

    def __len__(self) -> int:
        with self._lock:
            return len(self._buckets)


# TODO(security): replace in-memory session store with Redis/signed server-backed store for multi-instance Cloud Run, or front with Cloud Run IAP.
class _SessionStore:
    """Thread-safe bounded in-memory session store holding CSRF tokens with TTL."""

    def __init__(
        self,
        max_entries: int = SESSION_MAX_ENTRIES,
        ttl_seconds: int = SESSION_TTL_SECONDS,
    ) -> None:
        if max_entries <= 0:
            raise ValueError("max_entries must be positive")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self.max_entries = int(max_entries)
        self.ttl_seconds = int(ttl_seconds)
        self._sessions: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self._lock = threading.Lock()

    def _purge_expired(self, now: float) -> None:
        expired = [
            sid for sid, (_csrf, expires_at) in self._sessions.items() if expires_at <= now
        ]
        for sid in expired:
            del self._sessions[sid]

    def create(self) -> tuple[str, str]:
        """Create a new session and return ``(session_id, csrf_token)``."""
        now = time.monotonic()
        session_id = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(32)
        with self._lock:
            self._purge_expired(now)
            while len(self._sessions) >= self.max_entries:
                self._sessions.popitem(last=False)
            self._sessions[session_id] = (csrf_token, now + self.ttl_seconds)
        return session_id, csrf_token

    def get(self, session_id: str | None) -> str | None:
        """Return the ``csrf_token`` for a valid, unexpired session, else ``None``."""
        if not session_id:
            return None
        now = time.monotonic()
        with self._lock:
            entry = self._sessions.get(session_id)
            if entry is None:
                return None
            csrf_token, expires_at = entry
            if expires_at <= now:
                del self._sessions[session_id]
                return None
            self._sessions.move_to_end(session_id)
            return csrf_token

    def delete(self, session_id: str | None) -> None:
        """Remove a session if present."""
        if not session_id:
            return
        with self._lock:
            self._sessions.pop(session_id, None)


def _extract_cookie(cookie_header: str | None, name: str) -> str | None:
    if not cookie_header:
        return None
    for part in cookie_header.split(";"):
        key, sep, value = part.partition("=")
        if sep and key.strip() == name:
            cleaned = value.strip()
            if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
                cleaned = cleaned[1:-1]
            return cleaned or None
    return None


def _is_secure_request(request: Request) -> bool:
    # TODO(security): Cloud Run terminates TLS and forwards x-forwarded-proto=https so Secure is set in prod.
    forwarded = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


def _is_protected_path(path: str) -> bool:
    return (
        path == "/api"
        or path.startswith("/api/")
        or path.startswith("/adk")
        or path == "/auth/logout"
    )


def _has_valid_bearer(auth_header: str | None, expected_token: str | None) -> bool:
    if not expected_token or not auth_header or not auth_header.startswith("Bearer "):
        return False
    provided = auth_header.removeprefix("Bearer ")
    if not provided:
        return False
    return hmac.compare_digest(
        provided.encode("utf-8"), expected_token.encode("utf-8")
    )


def _sanitize_error(
    exc: Exception,
    cfg: AppSettings | None = None,
    *,
    fallback: str = "Request failed",
) -> str:
    if isinstance(exc, GitHubAPIError):
        raw = exc.message or f"GitHub API error (HTTP {exc.status_code})"
    else:
        raw = str(exc)
    masked = str(redact_sensitive(raw)) if raw else ""
    if cfg is not None:
        for secret_val in (
            cfg.api_token,
            cfg.github_token,
            cfg.gemini_api_key,
            cfg.github_webhook_secret,
        ):
            if secret_val and secret_val in masked:
                masked = masked.replace(secret_val, "[REDACTED]")
    lines = [line.strip() for line in masked.splitlines() if line.strip()]
    if not lines:
        return fallback
    return lines[0][:300]


def _should_persist_via_runtime(cfg: AppSettings) -> bool:
    try:
        return cfg.runs_log_path.resolve() == get_settings().runs_log_path.resolve()
    except OSError:
        return True


def _validate_ref_or_raise(branch: str) -> str:
    clean = branch.strip()
    if not clean or clean.startswith("/") or ".." in clean or not _REF_RE.match(clean):
        raise ValueError("Invalid git branch or ref name")
    return clean


def _validate_repo_or_raise(repo: str) -> str:
    clean = repo.strip()
    if not _REPO_RE.match(clean):
        raise ValueError("Invalid repository name")
    return clean


class _SecurityGuardMiddleware:
    """ASGI middleware enforcing method, size, rate-limit, auth, CSRF, and security headers."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        rate_limiter: InMemoryRateLimiter,
        session_store: _SessionStore,
        api_token: str | None,
        allowed_origins: list[str],
        web: bool,
    ) -> None:
        self.app = app
        self.rate_limiter = rate_limiter
        self.session_store = session_store
        self.api_token = api_token or None
        self.allowed_origins = frozenset(allowed_origins)
        self.web = web

    def _apply_headers(self, headers: MutableHeaders, *, path: str) -> None:
        if self.web and path.startswith("/adk"):
            # TODO(security): ADK built-in dev UI uses bundled assets; keep web=False in public API deployments or restrict behind IAP.
            headers["Content-Security-Policy"] = DEFAULT_CSP
        else:
            headers["Content-Security-Policy"] = DEFAULT_CSP
        for name, value in SECURITY_HEADERS.items():
            headers[name] = value

    async def _send_error(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        *,
        status_code: int,
        detail: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        resp_headers = dict(SECURITY_HEADERS)
        resp_headers["Content-Security-Policy"] = DEFAULT_CSP
        if extra_headers:
            resp_headers.update(extra_headers)
        response = JSONResponse(
            {"detail": detail}, status_code=status_code, headers=resp_headers
        )
        await response(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope.get("type")
        if scope_type == "websocket":
            path = str(scope.get("path", ""))
            headers = Headers(raw=scope.get("headers", []))
            if _is_protected_path(path):
                auth_header = headers.get("authorization")
                origin = headers.get("origin")
                origin_ok = (not origin) or (origin in self.allowed_origins)
                cookie_ok = False
                if not auth_header and self.api_token and origin_ok:
                    sid = _extract_cookie(headers.get("cookie"), SESSION_COOKIE_NAME)
                    cookie_ok = self.session_store.get(sid) is not None
                if not _has_valid_bearer(auth_header, self.api_token) and not cookie_ok:
                    await send({"type": "websocket.close", "code": 1008})
                    return
            await self.app(scope, receive, send)
            return

        if scope_type != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "")).upper()
        path = str(scope.get("path", ""))
        headers = Headers(raw=scope.get("headers", []))

        # 1. Reject disallowed HTTP methods (DELETE is allowed only on /api/v1/bots/<single-segment>).
        is_bot_delete_path = bool(_BOT_DELETE_PATH_RE.match(path))
        if method not in ALLOWED_METHODS or (method == "DELETE" and not is_bot_delete_path):
            allow_header = (
                "GET, POST, OPTIONS, DELETE" if is_bot_delete_path else "GET, POST, OPTIONS"
            )
            await self._send_error(
                scope,
                receive,
                send,
                status_code=405,
                detail="Method not allowed",
                extra_headers={"Allow": allow_header},
            )
            return

        # 2. Enforce MAX_BODY_BYTES on POST requests (Content-Length + streamed bytes).
        wrapped_receive: Receive = receive
        if method == "POST":
            raw_cl = headers.get("content-length")
            if raw_cl is not None:
                stripped = raw_cl.strip()
                if stripped:
                    try:
                        content_length = int(stripped)
                    except ValueError:
                        await self._send_error(
                            scope,
                            receive,
                            send,
                            status_code=400,
                            detail="Invalid Content-Length header",
                        )
                        return
                    if content_length < 0:
                        await self._send_error(
                            scope,
                            receive,
                            send,
                            status_code=400,
                            detail="Invalid Content-Length header",
                        )
                        return
                    if content_length > MAX_BODY_BYTES:
                        await self._send_error(
                            scope,
                            receive,
                            send,
                            status_code=413,
                            detail="Payload too large",
                        )
                        return

            chunks: list[bytes] = []
            total = 0
            while True:
                message = await receive()
                msg_type = message.get("type")
                if msg_type == "http.disconnect":
                    return
                if msg_type != "http.request":
                    continue
                chunk = message.get("body", b"")
                if chunk:
                    total += len(chunk)
                    if total > MAX_BODY_BYTES:
                        await self._send_error(
                            scope,
                            receive,
                            send,
                            status_code=413,
                            detail="Payload too large",
                        )
                        return
                    chunks.append(chunk)
                if not message.get("more_body", False):
                    break

            buffered = b"".join(chunks)
            replayed = False

            async def replay_receive() -> Message:
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {
                        "type": "http.request",
                        "body": buffered,
                        "more_body": False,
                    }
                return await receive()

            wrapped_receive = replay_receive

        # 3. Enforce rate limit on all paths except /healthz.
        if path != "/healthz":
            client = scope.get("client")
            client_key = client[0] if client and client[0] else "unknown"
            if not self.rate_limiter.allow(client_key):
                await self._send_error(
                    scope,
                    wrapped_receive,
                    send,
                    status_code=429,
                    detail="Too many requests",
                )
                return

        # 4. Authenticate /api/*, /adk*, and /auth/logout (fail closed when api_token is unset).
        # TODO(security): in production, front ADK web UI with Cloud Run IAM / Google Cloud IAP (OAuth 2.0 + MFA) rather than a shared static bearer token.
        if _is_protected_path(path):
            origin = headers.get("origin")
            acrm = headers.get("access-control-request-method")
            is_allowed_preflight = (
                method == "OPTIONS"
                and bool(self.api_token)
                and bool(origin)
                and bool(acrm)
                and origin in self.allowed_origins
            )
            if not is_allowed_preflight:
                auth_header = headers.get("authorization")
                if auth_header:
                    if not _has_valid_bearer(auth_header, self.api_token):
                        await self._send_error(
                            scope,
                            wrapped_receive,
                            send,
                            status_code=401,
                            detail="Authentication required",
                            extra_headers={"WWW-Authenticate": "Bearer"},
                        )
                        return
                    scope.setdefault("state", {})["auth_mode"] = "bearer"
                elif self.api_token:
                    session_id = _extract_cookie(
                        headers.get("cookie"), SESSION_COOKIE_NAME
                    )
                    csrf_token = self.session_store.get(session_id)
                    if csrf_token is None:
                        await self._send_error(
                            scope,
                            wrapped_receive,
                            send,
                            status_code=401,
                            detail="Authentication required",
                            extra_headers={"WWW-Authenticate": "Bearer"},
                        )
                        return
                    if method in {"POST", "DELETE"}:
                        provided_csrf = headers.get("x-csrf-token")
                        if not provided_csrf or not hmac.compare_digest(
                            provided_csrf.encode("utf-8"),
                            csrf_token.encode("utf-8"),
                        ):
                            await self._send_error(
                                scope,
                                wrapped_receive,
                                send,
                                status_code=403,
                                detail="Invalid or missing CSRF token",
                            )
                            return
                    scope.setdefault("state", {})["auth_mode"] = "cookie"
                else:
                    await self._send_error(
                        scope,
                        wrapped_receive,
                        send,
                        status_code=401,
                        detail="Authentication required",
                        extra_headers={"WWW-Authenticate": "Bearer"},
                    )
                    return

        # 5. Attach security headers to every response and mask unexpected errors.
        response_started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
                mutable = MutableHeaders(scope=message)
                self._apply_headers(mutable, path=path)
            await send(message)

        try:
            await self.app(scope, wrapped_receive, send_wrapper)
        except Exception as exc:
            log_json(
                "ERROR",
                "Unhandled server error",
                method=method,
                path=path,
                error_type=type(exc).__name__,
                error=redact_sensitive(str(exc)),
            )
            if not response_started:
                await self._send_error(
                    scope,
                    wrapped_receive,
                    send,
                    status_code=500,
                    detail="Internal server error",
                )
            else:
                raise


def _require_str(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing or invalid string field: {key}")
    return value.strip()


def _optional_str(
    payload: dict[str, Any], key: str, default: str | None = None
) -> str | None:
    value = payload.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError(f"Invalid string field: {key}")
    return value


def _optional_nonempty_str(payload: dict[str, Any], key: str) -> str | None:
    raw = _optional_str(payload, key)
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped if stripped else None


def _optional_bool(payload: dict[str, Any], key: str, default: bool = False) -> bool:
    value = payload.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"Invalid boolean field: {key}")
    return value


def _optional_int(
    payload: dict[str, Any], key: str, default: int, *, minimum: int = 1
) -> int:
    value = payload.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"Invalid integer field: {key}")
    return value


async def _dispatch_run(req: RunRequest, cfg: AppSettings) -> RunReceipt:
    payload = dict(req.payload)
    fields_set = req.model_fields_set
    demo = req.demo if "demo" in fields_set else cfg.default_demo
    explicit_env = req.environment if "environment" in fields_set else None
    tier_override = req.model_tier_override or _optional_nonempty_str(payload, "tier_override")
    persist_via_runtime = _should_persist_via_runtime(cfg)

    workflow = req.workflow
    receipt: RunReceipt
    if workflow == "architect":
        component_name = _require_str(payload, "component_name")
        requirements = _require_str(payload, "requirements")
        environment = (
            explicit_env
            or _optional_nonempty_str(payload, "environment")
            or "dev-python"
        )
        validate_safe_name(environment, kind="environment")
        if tier_override is not None:
            validate_safe_name(tier_override, kind="model tier")
        write_adr = _optional_bool(payload, "write_adr", False)
        raw_repo = _optional_nonempty_str(payload, "repo")
        repo = _validate_repo_or_raise(raw_repo) if raw_repo else None
        branch = _validate_ref_or_raise(_optional_nonempty_str(payload, "branch") or "main")
        open_pr = _optional_bool(payload, "open_pr", False)
        approved = (
            req.approved
            if "approved" in fields_set
            else _optional_bool(payload, "approved", False)
        )
        receipt = await run_architect(
            component_name=component_name,
            requirements=requirements,
            environment=environment,
            demo=demo,
            tier_override=tier_override,
            write_adr=write_adr,
            repo=repo,
            branch=branch,
            open_pr=open_pr,
            approved=approved,
            persist=persist_via_runtime,
        )
    elif workflow == "pr_review":
        raw_repo = (
            _optional_nonempty_str(payload, "repo")
            or cfg.default_repo
            or "client/demo-repo"
        )
        repo = _validate_repo_or_raise(raw_repo)
        pr_number = _optional_int(payload, "pr_number", 42, minimum=1)
        max_iterations = _optional_int(payload, "max_iterations", 3, minimum=1)
        environment = (
            explicit_env
            or _optional_nonempty_str(payload, "environment")
            or "dev-python"
        )
        validate_safe_name(environment, kind="environment")
        diff_override = _optional_str(payload, "diff_override")
        post_review = _optional_bool(payload, "post_review", True)
        push_fixes = _optional_bool(payload, "push_fixes", True)
        receipt = await run_pr_review(
            repo=repo,
            pr_number=pr_number,
            environment=environment,
            demo=demo,
            max_iterations=max_iterations,
            diff_override=diff_override,
            post_review=post_review,
            push_fixes=push_fixes,
            persist=persist_via_runtime,
        )
    elif workflow == "scraping_fleet":
        scraper_name = (
            _optional_nonempty_str(payload, "scraper_name") or "pricing-scraper"
        )
        validate_safe_name(scraper_name, kind="scraper")
        environment = (
            explicit_env
            or _optional_nonempty_str(payload, "environment")
            or "dev-scraper"
        )
        validate_safe_name(environment, kind="environment")
        approved = (
            req.approved
            if "approved" in fields_set
            else _optional_bool(payload, "approved", False)
        )
        simulate_failure = _optional_bool(payload, "simulate_failure", True)
        raw_repo = _optional_nonempty_str(payload, "repo")
        repo = _validate_repo_or_raise(raw_repo) if raw_repo else None
        target_url = _optional_nonempty_str(payload, "target_url")
        selector = _optional_nonempty_str(payload, "selector")
        target_file = (
            _optional_nonempty_str(payload, "target_file")
            or "scrapers/catalog_scraper.py"
        )
        branch = _validate_ref_or_raise(_optional_nonempty_str(payload, "branch") or "main")
        receipt = await run_scraping_fleet(
            scraper_name=scraper_name,
            environment=environment,
            demo=demo,
            approved=approved,
            simulate_failure=simulate_failure,
            repo=repo,
            target_url=target_url,
            selector=selector,
            target_file=target_file,
            branch=branch,
            persist=persist_via_runtime,
        )
    elif workflow == "bot":
        bot_name = req.bot_name if req.bot_name else _require_str(payload, "bot_name")
        validate_safe_name(bot_name, kind="bot")
        prompt = _require_str(payload, "prompt")
        approved = (
            req.approved
            if "approved" in fields_set
            else _optional_bool(payload, "approved", False)
        )
        raw_repo = _optional_nonempty_str(payload, "repo_override") or _optional_nonempty_str(
            payload, "repo"
        )
        repo_override = _validate_repo_or_raise(raw_repo) if raw_repo else None
        url_override = _optional_nonempty_str(payload, "url_override") or _optional_nonempty_str(
            payload, "target_url"
        )
        receipt = await run_declarative_bot(
            bot_name,
            prompt,
            demo=demo,
            approved=approved,
            repo_override=repo_override,
            url_override=url_override,
            persist=persist_via_runtime,
        )
    else:
        raise ValueError("Unsupported workflow")

    if not persist_via_runtime:
        append_run_receipt(receipt, cfg.runs_log_path)
    return receipt


def _serve_index_html() -> FileResponse:
    index_path = resolve_within(WEB_DIR, "index.html")
    if not index_path.is_file():
        raise HTTPException(status_code=404, detail="UI index not found")
    return FileResponse(index_path, media_type="text/html; charset=utf-8")


def create_app(
    settings: AppSettings | None = None,
    *,
    mount_adk: bool = True,
    web: bool = False,
) -> FastAPI:
    """Construct the hardened AgentOps FastAPI application."""
    cfg = settings if settings is not None else get_settings()
    allowed_origins = [origin.strip() for origin in cfg.allowed_origins if origin.strip()]
    if any("*" in origin for origin in allowed_origins):
        raise ValueError("Wildcard CORS origin '*' is not permitted")

    session_store = _SessionStore()

    app = FastAPI(
        title="AgentOps Control Plane",
        version="0.2.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.exception_handler(RequestValidationError)
    async def _validation_exception_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        sanitized = [
            {
                "loc": list(err.get("loc", ())),
                "msg": str(err.get("msg", "Invalid value")),
                "type": str(err.get("type", "value_error")),
            }
            for err in exc.errors()
        ]
        return JSONResponse({"detail": sanitized}, status_code=422)

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        log_json(
            "ERROR",
            "Unhandled route error",
            method=request.method,
            path=request.url.path,
            error_type=type(exc).__name__,
            error=redact_sensitive(str(exc)),
        )
        return JSONResponse({"detail": "Internal server error"}, status_code=500)

    # Register CORS first so _SecurityGuardMiddleware wraps it as outermost layer.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_methods=["GET", "POST", "OPTIONS", "DELETE"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-CSRF-Token",
            "X-Hub-Signature-256",
            "X-GitHub-Event",
        ],
        allow_credentials=False,
    )
    limiter = InMemoryRateLimiter(max_requests=cfg.rate_limit_rpm, window_seconds=60)
    app.add_middleware(
        _SecurityGuardMiddleware,
        rate_limiter=limiter,
        session_store=session_store,
        api_token=cfg.api_token,
        allowed_origins=allowed_origins,
        web=web,
    )

    @app.get("/")
    async def ui_index() -> FileResponse:
        return _serve_index_html()

    @app.get("/index.html")
    async def ui_index_html() -> FileResponse:
        return _serve_index_html()

    @app.get("/static/{filename:path}")
    async def ui_static(filename: str) -> FileResponse:
        media_type = ALLOWED_STATIC_FILES.get(filename)
        if media_type is None:
            raise HTTPException(status_code=404, detail="Not found")
        asset_path = resolve_within(WEB_DIR / "static", filename)
        if not asset_path.is_file():
            raise HTTPException(status_code=404, detail="Not found")
        return FileResponse(asset_path, media_type=media_type)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "agentops"}

    @app.post("/auth/login")
    async def auth_login(request: Request, body: _LoginRequest) -> JSONResponse:
        if not cfg.api_token or not body.token:
            raise HTTPException(status_code=401, detail="Invalid credentials")
        if not hmac.compare_digest(
            body.token.encode("utf-8"), cfg.api_token.encode("utf-8")
        ):
            raise HTTPException(status_code=401, detail="Invalid credentials")
        prior_sid = request.cookies.get(SESSION_COOKIE_NAME)
        if prior_sid:
            session_store.delete(prior_sid)
        session_id, csrf_token = session_store.create()
        response = JSONResponse({"authenticated": True, "csrf_token": csrf_token})
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=session_id,
            max_age=SESSION_TTL_SECONDS,
            path="/",
            secure=_is_secure_request(request),
            httponly=True,
            samesite="strict",
        )
        return response

    @app.post("/auth/logout")
    async def auth_logout(request: Request) -> JSONResponse:
        session_id = request.cookies.get(SESSION_COOKIE_NAME)
        session_store.delete(session_id)
        response = JSONResponse({"authenticated": False})
        response.delete_cookie(
            key=SESSION_COOKIE_NAME,
            path="/",
            secure=_is_secure_request(request),
            httponly=True,
            samesite="strict",
        )
        return response

    @app.get("/auth/me")
    async def auth_me(request: Request) -> dict[str, Any]:
        token_configured = bool(cfg.api_token)
        session_id = request.cookies.get(SESSION_COOKIE_NAME)
        csrf_token = session_store.get(session_id) if token_configured else None
        authenticated = csrf_token is not None or _has_valid_bearer(
            request.headers.get("authorization"), cfg.api_token
        )
        return {
            "authenticated": authenticated,
            "csrf_token": csrf_token,
            "default_repo": cfg.default_repo,
            "token_configured": token_configured,
        }

    @app.get("/api/v1/status")
    async def get_status() -> dict[str, Any]:
        integrations = await check_integrations(cfg)
        return {
            "github": integrations["github"],
            "gemini": integrations["gemini"],
            "default_repo": cfg.default_repo,
            "allowed_scraper_hosts": list(cfg.allowed_scraper_hosts),
            "counts": {
                "environments": len(list_environments()),
                "bots": len(list_bots()),
                "runs": len(load_run_receipts(cfg.runs_log_path)),
            },
        }

    @app.get("/api/v1/environments")
    async def get_environments() -> dict[str, Any]:
        return {"environments": [env.model_dump() for env in list_environments()]}

    @app.post("/api/v1/environments", status_code=201)
    async def create_environment(body: EnvironmentProfile) -> dict[str, Any]:
        try:
            save_environment(body)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(
                status_code=400, detail=_sanitize_error(exc, cfg)
            ) from None
        return {"environment": body.model_dump()}

    @app.get("/api/v1/environments/{name}/dockerfile")
    async def get_environment_dockerfile(name: str) -> dict[str, str]:
        try:
            validate_safe_name(name, kind="environment")
            env = load_environment(name)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=_sanitize_error(exc, cfg)
            ) from None
        except FileNotFoundError:
            raise HTTPException(
                status_code=404, detail="Environment not found"
            ) from None
        project = (
            cfg.gcp_project
            if cfg.gcp_project and _GCP_ID_RE.match(cfg.gcp_project)
            else "YOUR_PROJECT"
        )
        region = (
            cfg.gcp_location
            if cfg.gcp_location
            and cfg.gcp_location != "global"
            and _GCP_ID_RE.match(cfg.gcp_location)
            else "us-central1"
        )
        return {
            "environment": env.name,
            "dockerfile": render_env_dockerfile(env),
            "deploy_command": _build_deploy_command(
                env_name=env.name,
                project=project,
                region=region,
                secrets=dict(env.secrets or {}),
            ),
        }

    @app.get("/api/v1/bots")
    async def get_bots() -> dict[str, Any]:
        return {"bots": [bot.model_dump() for bot in list_bots()]}

    @app.post("/api/v1/bots", status_code=201)
    async def create_bot(body: BotDefinition) -> dict[str, Any]:
        try:
            save_bot(body)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(
                status_code=400, detail=_sanitize_error(exc, cfg)
            ) from None
        return {"bot": body.model_dump()}

    @app.delete("/api/v1/bots/{name}")
    async def remove_bot(name: str) -> dict[str, str]:
        try:
            validate_safe_name(name, kind="bot")
            delete_bot(name)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=_sanitize_error(exc, cfg)
            ) from None
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Bot not found") from None
        return {"deleted": name}

    @app.post("/api/v1/bots/generate")
    async def generate_bot(body: BotGenerateRequest) -> dict[str, Any]:
        try:
            validate_safe_name(body.environment, kind="environment")
            validate_safe_name(body.model_tier, kind="model tier")
            repo = (
                _validate_repo_or_raise(body.repo)
                if body.repo and body.repo.strip()
                else None
            )
            bot, cost = await generate_bot_definition(
                body.description,
                repo=repo,
                environment=body.environment,
                model_tier=body.model_tier,
                demo=cfg.default_demo,
            )
        except (
            ValueError,
            FileNotFoundError,
            GitHubAPIError,
            RuntimeError,
            PermissionError,
        ) as exc:
            raise HTTPException(
                status_code=400, detail=_sanitize_error(exc, cfg)
            ) from None
        return {"bot": bot.model_dump(), "cost": cost}

    @app.get("/api/v1/models")
    async def get_models() -> dict[str, Any]:
        return load_models_catalog().model_dump()

    @app.get("/api/v1/cost-report")
    async def get_cost_report(
        baseline_monthly_usd: float | None = Query(default=None, ge=0.0),
        projected_runs_per_month: int = Query(default=1000, ge=1, le=100_000_000),
    ) -> dict[str, Any]:
        receipts = load_run_receipts(cfg.runs_log_path)
        return summarize_receipts(
            receipts,
            baseline_monthly_usd=baseline_monthly_usd,
            projected_runs_per_month=projected_runs_per_month,
        )

    @app.get("/api/v1/runs")
    async def get_runs(limit: int = Query(default=30)) -> dict[str, Any]:
        clamped = max(1, min(200, int(limit)))
        receipts = list(reversed(load_run_receipts(cfg.runs_log_path)))[:clamped]
        return {"runs": [r.model_dump() for r in receipts]}

    @app.get("/api/v1/runs/{run_id}", response_model=RunReceipt)
    async def get_run(run_id: str) -> dict[str, Any]:
        receipt = get_run_receipt(run_id, cfg.runs_log_path)
        if receipt is None:
            raise HTTPException(status_code=404, detail="Run not found")
        return receipt.model_dump()

    approval_lock = threading.Lock()
    in_flight_approvals: set[str] = set()

    @app.post("/api/v1/runs/{run_id}/approve", response_model=RunReceipt)
    async def approve_run(run_id: str, body: ApproveRunRequest) -> dict[str, Any]:
        with approval_lock:
            receipt = get_run_receipt(run_id, cfg.runs_log_path)
            if receipt is None:
                raise HTTPException(status_code=404, detail="Run not found")
            if receipt.status != "awaiting_approval":
                raise HTTPException(status_code=400, detail="Run is not awaiting approval")
            for existing in load_run_receipts(cfg.runs_log_path):
                ex_out = existing.output if isinstance(existing.output, dict) else {}
                if ex_out.get("approved_run_id") == run_id or ex_out.get("rejected_run_id") == run_id:
                    raise HTTPException(status_code=409, detail="Run has already been resolved")
            if run_id in in_flight_approvals:
                raise HTTPException(status_code=409, detail="Approval already in progress")
            in_flight_approvals.add(run_id)

        out = dict(receipt.output) if isinstance(receipt.output, dict) else {}
        try:
            if not body.approved:
                rejected = make_run_receipt(
                    workflow_name=receipt.workflow,
                    env_name=receipt.environment,
                    mode=receipt.mode,
                    status="failed",
                    started_at=utc_now_iso(),
                    tracker=CostTracker(load_models_catalog()),
                    output={**out, "rejected_run_id": run_id, "stop_reason": "rejected"},
                    iterations=receipt.iterations,
                    error="Rejected by operator",
                    persist=False,
                )
                append_run_receipt(rejected, cfg.runs_log_path)
                return rejected.model_dump()

            try:
                if receipt.workflow == "scraping_fleet":
                    resumed = await run_scraping_fleet(
                        scraper_name=str(out["scraper_name"]),
                        environment=receipt.environment,
                        demo=(receipt.mode == "demo"),
                        approved=True,
                        repo=out.get("repo"),
                        target_url=out.get("target_url"),
                        selector=out.get("selector"),
                        target_file=out.get("target_file") or "scrapers/catalog_scraper.py",
                        branch=out.get("branch") or "main",
                        resume_diagnosis=out.get("diagnosis"),
                        persist=False,
                    )
                elif receipt.workflow == "architect":
                    resumed = await run_architect(
                        component_name=str(out["component_name"]),
                        requirements=str(out.get("requirements") or "Approved ADR PR"),
                        environment=receipt.environment,
                        demo=(receipt.mode == "demo"),
                        repo=out.get("repo"),
                        branch=out.get("branch") or "main",
                        open_pr=True,
                        approved=True,
                        persist=False,
                    )
                elif receipt.workflow == "bot":
                    resumed = await run_declarative_bot(
                        str(out["bot_name"]),
                        str(out.get("prompt") or "Approved run"),
                        demo=(receipt.mode == "demo"),
                        approved=True,
                        repo_override=out.get("repo"),
                        url_override=out.get("target_url"),
                        persist=False,
                    )
                else:
                    raise HTTPException(
                        status_code=400, detail="Unsupported workflow for approval"
                    )
            except HTTPException:
                raise
            except (
                KeyError,
                ValueError,
                FileNotFoundError,
                GitHubAPIError,
                RuntimeError,
                PermissionError,
            ) as exc:
                raise HTTPException(
                    status_code=400,
                    detail=_sanitize_error(exc, cfg, fallback="Failed to resume run"),
                ) from None

            if isinstance(resumed.output, dict):
                resumed.output["approved_run_id"] = run_id
            append_run_receipt(resumed, cfg.runs_log_path)
            return resumed.model_dump()
        finally:
            with approval_lock:
                in_flight_approvals.discard(run_id)

    @app.post("/api/v1/runs", response_model=RunReceipt)
    async def create_run(run_request: RunRequest) -> dict[str, Any]:
        try:
            receipt = await _dispatch_run(run_request, cfg)
        except (
            ValueError,
            FileNotFoundError,
            GitHubAPIError,
            RuntimeError,
            PermissionError,
        ) as exc:
            raise HTTPException(
                status_code=400,
                detail=_sanitize_error(exc, cfg, fallback="Invalid workflow request"),
            ) from None
        except Exception as exc:
            log_json(
                "ERROR",
                "Workflow run dispatch failed",
                workflow=run_request.workflow,
                error_type=type(exc).__name__,
                error=redact_sensitive(str(exc)),
            )
            raise HTTPException(
                status_code=500, detail="Internal server error"
            ) from None
        return receipt.model_dump()

    @app.post("/webhooks/github")
    async def github_webhook(request: Request) -> JSONResponse:
        secret = cfg.github_webhook_secret
        if not secret:
            return JSONResponse(
                {"detail": "Webhook secret not configured"}, status_code=503
            )

        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return JSONResponse({"detail": "Payload too large"}, status_code=413)

        signature = request.headers.get("X-Hub-Signature-256")
        if not verify_github_signature(body, signature, secret):
            return JSONResponse({"detail": "Invalid signature"}, status_code=401)

        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse({"detail": "Invalid JSON payload"}, status_code=400)

        if not isinstance(data, dict):
            return JSONResponse({"detail": "Invalid JSON payload"}, status_code=400)

        raw_event = request.headers.get("X-GitHub-Event", "").strip()
        event_name = _EVENT_SAFE_RE.sub("", raw_event)[:64] or "unknown"

        if event_name == "ping":
            return JSONResponse({"status": "pong"}, status_code=200)

        if event_name == "pull_request" and data.get("action") in _PR_TRIGGER_ACTIONS:
            repository = data.get("repository")
            repo = repository.get("full_name") if isinstance(repository, dict) else None
            pull_request = data.get("pull_request")
            pr_number = data.get("number")
            if pr_number is None and isinstance(pull_request, dict):
                pr_number = pull_request.get("number")

            if (
                not isinstance(repo, str)
                or len(repo) > 200
                or not _REPO_RE.match(repo.strip())
            ):
                return JSONResponse(
                    {"detail": "Invalid repository field"}, status_code=400
                )
            if (
                isinstance(pr_number, bool)
                or not isinstance(pr_number, int)
                or pr_number <= 0
            ):
                return JSONResponse(
                    {"detail": "Invalid pull request number"}, status_code=400
                )

            try:
                receipt = await run_pr_review(
                    repo=repo.strip(),
                    pr_number=pr_number,
                    demo=cfg.default_demo,
                )
            except (ValueError, FileNotFoundError):
                return JSONResponse(
                    {"detail": "Invalid pull request event"}, status_code=400
                )
            except Exception as exc:
                log_json(
                    "ERROR",
                    "GitHub webhook handler failed",
                    event=event_name,
                    error_type=type(exc).__name__,
                    error=redact_sensitive(str(exc)),
                )
                return JSONResponse(
                    {"detail": "Internal server error"}, status_code=500
                )
            return JSONResponse(receipt.model_dump(), status_code=200)

        return JSONResponse(
            {"status": "ignored", "event": event_name}, status_code=200
        )

    if mount_adk:
        adk_app = get_fast_api_app(
            agents_dir=str(REPO_ROOT),
            web=web,
            allow_origins=list(allowed_origins),
            auto_create_session=True,
            max_llm_calls=25,
        )
        app.mount("/adk", adk_app)

    return app


if __name__ == "__main__":
    import uvicorn

    load_dotenv_if_enabled()
    runtime_cfg = get_settings()
    uvicorn.run(create_app(runtime_cfg), host=runtime_cfg.host, port=runtime_cfg.port)
