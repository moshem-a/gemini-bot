"""FastAPI control plane and webhook server for AgentOps."""

from __future__ import annotations

from collections import OrderedDict, deque
import hashlib
import hmac
import json
import re
import threading
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from google.adk.cli.fast_api import get_fast_api_app
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agentops.config import (
    REPO_ROOT,
    AppSettings,
    get_settings,
    list_bots,
    list_environments,
    load_models_catalog,
    validate_safe_name,
)
from agentops.cost import (
    load_run_receipts,
    log_json,
    redact_sensitive,
    summarize_receipts,
)
from agentops.runtime import run_declarative_bot
from agentops.schemas import RunReceipt, RunRequest
from agentops.workflows import (
    run_architect,
    run_pr_review,
    run_scraping_fleet,
)

MAX_BODY_BYTES = 1_048_576  # 1 MiB
ALLOWED_METHODS = frozenset({"GET", "POST", "OPTIONS"})
DEFAULT_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "object-src 'none'; frame-ancestors 'none'; base-uri 'self'"
)
SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

_REPO_RE = re.compile(r"\A[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\Z")
_PR_TRIGGER_ACTIONS = frozenset({"opened", "synchronize", "reopened"})
_EVENT_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]")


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


def _is_protected_path(path: str) -> bool:
    return path == "/api" or path.startswith("/api/") or path.startswith("/adk")


def _has_valid_bearer(auth_header: str | None, expected_token: str | None) -> bool:
    if not expected_token or not auth_header or not auth_header.startswith("Bearer "):
        return False
    provided = auth_header.removeprefix("Bearer ")
    if not provided:
        return False
    return hmac.compare_digest(
        provided.encode("utf-8"), expected_token.encode("utf-8")
    )


class _SecurityGuardMiddleware:
    """ASGI middleware enforcing method, size, rate-limit, auth, and security headers."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        rate_limiter: InMemoryRateLimiter,
        api_token: str | None,
        allowed_origins: list[str],
        web: bool,
    ) -> None:
        self.app = app
        self.rate_limiter = rate_limiter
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
        path = scope.get("path", "")
        resp_headers = dict(SECURITY_HEADERS)
        if self.web and path.startswith("/adk"):
            # TODO(security): ADK built-in dev UI uses bundled assets; keep web=False in public API deployments or restrict behind IAP.
            resp_headers["Content-Security-Policy"] = DEFAULT_CSP
        else:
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
            path = scope.get("path", "")
            headers = Headers(raw=scope.get("headers", []))
            if _is_protected_path(path) and not _has_valid_bearer(
                headers.get("authorization"), self.api_token
            ):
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

        # 1. Reject disallowed HTTP methods.
        if method not in ALLOWED_METHODS:
            await self._send_error(
                scope,
                receive,
                send,
                status_code=405,
                detail="Method not allowed",
                extra_headers={"Allow": "GET, POST, OPTIONS"},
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

        # 4. Authenticate /api/* and /adk* (fail closed when api_token is unset).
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
            if not is_allowed_preflight and not _has_valid_bearer(
                headers.get("authorization"), self.api_token
            ):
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


def _optional_str(payload: dict[str, Any], key: str, default: str | None = None) -> str | None:
    value = payload.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError(f"Invalid string field: {key}")
    return value


def _optional_bool(payload: dict[str, Any], key: str, default: bool = False) -> bool:
    value = payload.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"Invalid boolean field: {key}")
    return value


def _optional_int(payload: dict[str, Any], key: str, default: int, *, minimum: int = 1) -> int:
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
    tier_override = req.model_tier_override or _optional_str(payload, "tier_override")

    workflow = req.workflow
    if workflow == "architect":
        component_name = _require_str(payload, "component_name")
        requirements = _require_str(payload, "requirements")
        environment = (
            explicit_env
            or _optional_str(payload, "environment", "dev-python")
            or "dev-python"
        )
        validate_safe_name(environment, kind="environment")
        if tier_override is not None:
            validate_safe_name(tier_override, kind="model tier")
        write_adr = _optional_bool(payload, "write_adr", False)
        return await run_architect(
            component_name=component_name,
            requirements=requirements,
            environment=environment,
            demo=demo,
            tier_override=tier_override,
            write_adr=write_adr,
        )

    if workflow == "pr_review":
        repo = _optional_str(payload, "repo", "client/demo-repo") or "client/demo-repo"
        if not _REPO_RE.match(repo):
            raise ValueError("Invalid repository name")
        pr_number = _optional_int(payload, "pr_number", 42, minimum=1)
        max_iterations = _optional_int(payload, "max_iterations", 3, minimum=1)
        environment = (
            explicit_env
            or _optional_str(payload, "environment", "dev-python")
            or "dev-python"
        )
        validate_safe_name(environment, kind="environment")
        diff_override = _optional_str(payload, "diff_override")
        return await run_pr_review(
            repo=repo,
            pr_number=pr_number,
            environment=environment,
            demo=demo,
            max_iterations=max_iterations,
            diff_override=diff_override,
        )

    if workflow == "scraping_fleet":
        scraper_name = (
            _optional_str(payload, "scraper_name", "pricing-scraper")
            or "pricing-scraper"
        )
        validate_safe_name(scraper_name, kind="scraper")
        environment = (
            explicit_env
            or _optional_str(payload, "environment", "dev-scraper")
            or "dev-scraper"
        )
        validate_safe_name(environment, kind="environment")
        approved = (
            req.approved
            if "approved" in fields_set
            else _optional_bool(payload, "approved", False)
        )
        simulate_failure = _optional_bool(payload, "simulate_failure", True)
        return await run_scraping_fleet(
            scraper_name=scraper_name,
            environment=environment,
            demo=demo,
            approved=approved,
            simulate_failure=simulate_failure,
        )

    if workflow == "bot":
        bot_name = req.bot_name if req.bot_name else _require_str(payload, "bot_name")
        validate_safe_name(bot_name, kind="bot")
        prompt = _require_str(payload, "prompt")
        return await run_declarative_bot(bot_name, prompt, demo=demo)

    raise ValueError("Unsupported workflow")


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

    app = FastAPI(
        title="AgentOps Control Plane",
        version="0.1.0",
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
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-Hub-Signature-256",
            "X-GitHub-Event",
        ],
        allow_credentials=False,
    )
    limiter = InMemoryRateLimiter(max_requests=cfg.rate_limit_rpm, window_seconds=60)
    app.add_middleware(
        _SecurityGuardMiddleware,
        rate_limiter=limiter,
        api_token=cfg.api_token,
        allowed_origins=allowed_origins,
        web=web,
    )

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "agentops"}

    @app.get("/api/v1/environments")
    async def get_environments() -> dict[str, Any]:
        return {"environments": [env.model_dump() for env in list_environments()]}

    @app.get("/api/v1/bots")
    async def get_bots() -> dict[str, Any]:
        return {"bots": [bot.model_dump() for bot in list_bots()]}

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

    @app.post("/api/v1/runs", response_model=RunReceipt)
    async def create_run(run_request: RunRequest) -> dict[str, Any]:
        try:
            receipt = await _dispatch_run(run_request, cfg)
        except (ValueError, FileNotFoundError):
            raise HTTPException(
                status_code=400, detail="Invalid workflow request"
            ) from None
        except PermissionError:
            raise HTTPException(
                status_code=403, detail="Action not permitted"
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

    runtime_cfg = get_settings()
    uvicorn.run(create_app(runtime_cfg), host=runtime_cfg.host, port=runtime_cfg.port)
