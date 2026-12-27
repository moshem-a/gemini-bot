"""Pydantic v2 data contracts and strict input validators for AgentOps."""

from __future__ import annotations

import re
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Use \A...\Z instead of ^...$ so trailing newlines cannot bypass validation.
ENTITY_NAME_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,63}\Z")
REPO_SLUG_RE = re.compile(r"\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
BASE_IMAGE_RE = re.compile(r"\A[a-zA-Z0-9][a-zA-Z0-9._/@:-]{0,254}\Z")
PIP_PACKAGE_RE = re.compile(
    r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,100}"
    r"(?:\[[A-Za-z0-9._,-]{1,64}\])?"
    r"(?:(?:==|~=)[A-Za-z0-9.*_+-]{1,64})?\Z"
)
SYSTEM_PACKAGE_RE = re.compile(r"\A[a-z0-9][a-z0-9.+-]{0,100}\Z")
ENV_VAR_KEY_RE = re.compile(r"\A[A-Z][A-Z0-9_]{0,127}\Z")
SECRET_REF_RE = re.compile(r"\A[^\s\x00;|&$`(){}<>\\\"']{1,512}\Z")
CPU_SPEC_RE = re.compile(r"\A[0-9]+(?:\.[0-9]+|m)?\Z")
MEMORY_SPEC_RE = re.compile(r"\A[0-9]+(?:Mi|Gi|M|G)\Z")


def validate_base_image(value: str) -> str:
    """Validate a container base image reference against an allow-list."""
    if not isinstance(value, str) or not BASE_IMAGE_RE.match(value) or ".." in value:
        raise ValueError(f"Invalid base_image reference: {value!r}")
    return value


def validate_pip_package(value: str) -> str:
    """Validate a Python package requirement against shell-safe characters."""
    if not isinstance(value, str) or not PIP_PACKAGE_RE.match(value):
        raise ValueError(f"Invalid Python package specifier: {value!r}")
    return value


def validate_system_package(value: str) -> str:
    """Validate an OS (apt) package name against an allow-list."""
    if not isinstance(value, str) or not SYSTEM_PACKAGE_RE.match(value):
        raise ValueError(f"Invalid system package name: {value!r}")
    return value


def validate_secret_key(value: str) -> str:
    """Validate an environment variable name used for secret injection."""
    if not isinstance(value, str) or not ENV_VAR_KEY_RE.match(value):
        raise ValueError(f"Invalid secret environment variable name: {value!r}")
    return value


def _is_sensitive_filename(name: str) -> bool:
    lowered = name.lower()
    return (
        lowered == ".env"
        or lowered.startswith(".env.")
        or lowered.endswith(".pem")
        or lowered.endswith(".key")
        or lowered.startswith("id_rsa")
    )


def _validate_optional_repo(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if not REPO_SLUG_RE.match(stripped):
        raise ValueError(f"Invalid repository slug: {value!r}")
    owner, name = stripped.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise ValueError(f"Invalid repository slug: {value!r}")
    return stripped


def _validate_optional_http_url(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    parsed = urlparse(stripped)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Invalid target_url: {value!r}")
    return stripped


BotToolName = Literal[
    "list_prs",
    "get_repo_tree",
    "read_repo_file",
    "fetch_url",
    "open_issue",
    "open_pr",
]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModelPricing(_StrictModel):
    """Per-1M-token pricing in USD (including thinking tokens)."""

    input_per_1m: float = Field(ge=0)
    output_per_1m: float = Field(ge=0)
    cached_input_per_1m: float = Field(ge=0)


class ModelTierConfig(_StrictModel):
    """Configuration for a logical model tier."""

    model: str = Field(min_length=1, max_length=128)
    thinking_level: Literal["minimal", "low", "medium", "high", "xhigh"]
    service_tier: Literal["standard", "flex", "priority"] = "flex"
    description: str = ""
    standard_pricing: ModelPricing
    flex_pricing: ModelPricing
    alternatives: list[str] = Field(default_factory=list)


class ModelsCatalog(_StrictModel):
    """Catalog of configured model tiers and pricing metadata."""

    version: str = "1"
    default_tier: str = "fast"
    committed_spend_discount_pct: float = Field(default=10.0, ge=0, le=100)
    tiers: dict[str, ModelTierConfig]


class EnvironmentPermissions(_StrictModel):
    """Access control and HITL approval rules for an environment snapshot."""

    allowed_roles: list[str]
    can_edit: list[str]
    hitl_required_tools: list[str] = Field(default_factory=list)
    allowed_workspace_paths: list[str] = Field(default_factory=lambda: ["."])


class McpServerRef(_StrictModel):
    """Declarative reference to an MCP server configured via environment variables."""

    name: str = Field(min_length=1, max_length=64)
    transport: Literal["streamable_http", "stdio"] = "streamable_http"
    url_env: str | None = None
    auth_header_env: str | None = None
    tool_filter: list[str] = Field(default_factory=list)

    @field_validator("url_env", "auth_header_env")
    @classmethod
    def _check_env_var(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_secret_key(value)


class EnvironmentProfile(_StrictModel):
    """Cloud Agent Environment Snapshot profile definition."""

    name: str
    description: str
    base_image: str = "python:3.13-slim"
    packages: list[str] = Field(default_factory=list)
    system_packages: list[str] = Field(default_factory=list)
    secrets: dict[str, str] = Field(default_factory=dict)
    mcp_servers: list[McpServerRef] = Field(default_factory=list)
    model_tier_default: str = "fast"
    permissions: EnvironmentPermissions
    cpu: str = "1"
    memory: str = "1Gi"
    max_instances: int = Field(default=5, ge=1, le=100)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if not ENTITY_NAME_RE.match(value):
            raise ValueError(f"Invalid environment name: {value!r}")
        return value

    @field_validator("base_image")
    @classmethod
    def _check_base_image(cls, value: str) -> str:
        return validate_base_image(value)

    @field_validator("packages")
    @classmethod
    def _check_packages(cls, values: list[str]) -> list[str]:
        return [validate_pip_package(item) for item in values]

    @field_validator("system_packages")
    @classmethod
    def _check_system_packages(cls, values: list[str]) -> list[str]:
        return [validate_system_package(item) for item in values]

    @field_validator("secrets")
    @classmethod
    def _check_secrets(cls, mapping: dict[str, str]) -> dict[str, str]:
        validated: dict[str, str] = {}
        for key, ref in mapping.items():
            clean_key = validate_secret_key(key)
            if not isinstance(ref, str) or not SECRET_REF_RE.match(ref):
                raise ValueError(
                    f"Invalid secret resource reference for key {clean_key!r}"
                )
            validated[clean_key] = ref
        return validated

    @field_validator("cpu")
    @classmethod
    def _check_cpu(cls, value: str) -> str:
        if not CPU_SPEC_RE.match(value):
            raise ValueError(f"Invalid cpu specification: {value!r}")
        return value

    @field_validator("memory")
    @classmethod
    def _check_memory(cls, value: str) -> str:
        if not MEMORY_SPEC_RE.match(value):
            raise ValueError(f"Invalid memory specification: {value!r}")
        return value


class BotDefinition(_StrictModel):
    """Declarative no-code bot configuration."""

    name: str
    description: str
    environment: str
    model_tier: str = "fast"
    schedule_cron: str | None = None
    instruction: str = Field(min_length=1)
    output_dir: str = "outputs"
    hitl_required: bool = False
    repo: str | None = None
    target_url: str | None = None
    tools: list[BotToolName] = Field(default_factory=list)

    @field_validator("name", "environment")
    @classmethod
    def _check_identifier(cls, value: str) -> str:
        if not ENTITY_NAME_RE.match(value):
            raise ValueError(f"Invalid identifier: {value!r}")
        return value

    @field_validator("schedule_cron")
    @classmethod
    def _check_schedule_cron(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped if stripped else None

    @field_validator("repo")
    @classmethod
    def _check_repo(cls, value: str | None) -> str | None:
        return _validate_optional_repo(value)

    @field_validator("target_url")
    @classmethod
    def _check_target_url(cls, value: str | None) -> str | None:
        return _validate_optional_http_url(value)

    @field_validator("output_dir")
    @classmethod
    def _check_output_dir(cls, value: str) -> str:
        if not value or "\x00" in value or "\\" in value or value.startswith("/") or ".." in value.split("/"):
            raise ValueError(f"Invalid output_dir: {value!r}")
        return value


class TokenUsageRecord(_StrictModel):
    """Token consumption and estimated cost for a single model or workflow step."""

    step: str
    tier: str
    model: str
    service_tier: str
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: float = 0.0
    estimated_cost_usd: float = 0.0
    demo: bool = False


class ArchitecturePlan(_StrictModel):
    """Structured output of the architect workflow."""

    component_name: str
    summary: str
    components: list[str]
    api_contracts: list[str]
    risks: list[str]
    adr_markdown: str


class ReviewIssue(_StrictModel):
    """A single finding returned by the PR reviewer."""

    file: str
    severity: Literal["low", "medium", "high", "critical"]
    message: str
    suggestion: str


class ReviewVerdict(_StrictModel):
    """Structured verdict produced by the PR reviewer step."""

    approved: bool
    summary: str
    issues: list[ReviewIssue] = Field(default_factory=list)


class FileUpdate(_StrictModel):
    """A full-file replacement proposed by a developer or remediation step."""

    path: str
    content: str

    @field_validator("path")
    @classmethod
    def _check_path(cls, value: str) -> str:
        if (
            not isinstance(value, str)
            or not value
            or value.startswith("/")
            or "\\" in value
            or "\x00" in value
        ):
            raise ValueError(f"Invalid file update path: {value!r}")
        parts = value.split("/")
        for part in parts:
            if not part or part in {".", ".."} or _is_sensitive_filename(part):
                raise ValueError(f"Invalid or sensitive file update path: {value!r}")
        return value


class DeveloperPatch(_StrictModel):
    """Structured patch produced by the developer step in the PR review loop."""

    summary: str
    files_changed: list[str]
    patch_diff: str
    addressed_issues: int = 0
    updated_files: list[FileUpdate] = Field(default_factory=list)


class ScraperHealth(_StrictModel):
    """Health check snapshot for a single scraper target."""

    scraper_name: str
    healthy: bool
    status_code: int
    error_message: str | None = None
    failure_rate_pct: float = 0.0
    target_url: str | None = None
    selector: str | None = None
    matched_count: int | None = None
    sample_values: list[str] = Field(default_factory=list)


class ScraperDiagnosis(_StrictModel):
    """Root-cause diagnosis and proposed remediation for an unhealthy scraper."""

    scraper_name: str
    root_cause: str
    confidence: float
    proposed_fix: str
    target_file: str
    safe_to_auto_verify: bool = True
    updated_selector: str | None = None
    updated_file_content: str | None = None


class ScraperVerification(_StrictModel):
    """Verification outcome after applying a scraper fix in dev."""

    verified: bool
    details: str
    pr_url: str | None = None
    deployed_env: str | None = None


class RunReceipt(_StrictModel):
    """Audit and cost receipt persisted for each workflow or bot execution."""

    run_id: str
    workflow: str
    environment: str
    mode: Literal["live", "demo"]
    status: Literal["completed", "awaiting_approval", "failed"]
    started_at: str
    finished_at: str
    iterations: int = 1
    hitl_pending_action: str | None = None
    total_input_tokens: int = 0
    total_cached_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cost_usd: float = 0.0
    total_cost_with_sp_usd: float = 0.0
    steps: list[TokenUsageRecord] = Field(default_factory=list)
    output: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


class RunRequest(_StrictModel):
    """API request payload for dispatching a workflow or declarative bot."""

    workflow: Literal["architect", "pr_review", "scraping_fleet", "bot"]
    environment: str = "dev-python"
    demo: bool = False
    approved: bool = False
    payload: dict[str, Any] = Field(default_factory=dict)
    bot_name: str | None = None
    model_tier_override: str | None = None


class BotGenerateRequest(_StrictModel):
    """API request payload for generating a declarative bot definition from natural language."""

    description: str = Field(min_length=5, max_length=2000)
    repo: str | None = None
    environment: str = "dev-python"
    model_tier: str = "fast"

    @field_validator("repo")
    @classmethod
    def _check_repo(cls, value: str | None) -> str | None:
        return _validate_optional_repo(value)


class ApproveRunRequest(_StrictModel):
    """API request payload for approving or rejecting a paused HITL run."""

    approved: bool = True
