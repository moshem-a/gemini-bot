"""Configuration loading, safe path resolution, and YAML catalog loaders."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from agentops.schemas import (
    BotDefinition,
    EnvironmentProfile,
    ModelsCatalog,
    ModelTierConfig,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SAFE_NAME_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,63}\Z")
DEFAULT_ALLOWED_ORIGINS = ["http://127.0.0.1:8000", "http://localhost:8000"]


def validate_safe_name(name: str, kind: str = "name") -> str:
    """Validate an entity name (lowercase ASCII slug, 1-64 chars, no separators)."""
    if not isinstance(name, str) or not SAFE_NAME_RE.match(name):
        raise ValueError(
            f"Invalid {kind} {name!r}: must match ^[a-z0-9][a-z0-9_-]{{0,63}}$"
        )
    return name


def resolve_within(base_dir: Path, relative_path: str | Path) -> Path:
    """Resolve `relative_path` strictly inside `base_dir`, blocking traversal and symlink escapes."""
    raw = os.fspath(relative_path)
    if not isinstance(raw, str) or not raw:
        raise ValueError("Path must be a non-empty relative path")
    if "\x00" in raw or "\\" in raw:
        raise ValueError("Path contains forbidden characters")

    rel = Path(raw)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError("Path traversal outside base directory is not allowed")

    base_resolved = base_dir.resolve()
    candidate = (base_resolved / rel).resolve()
    if not candidate.is_relative_to(base_resolved):
        raise ValueError("Resolved path escapes base directory")
    return candidate


def _optional_str(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _parse_bool(value: str | None, *, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value: {value!r}")


def _parse_int(value: str | None, *, default: int, name: str, minimum: int, maximum: int | None = None) -> int:
    if value is None or not value.strip():
        return default
    try:
        parsed = int(value.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if parsed < minimum or (maximum is not None and parsed > maximum):
        raise ValueError(f"{name} is out of allowed range")
    return parsed


def _parse_allowed_origins(value: str | None) -> list[str]:
    if value is None or not value.strip():
        return list(DEFAULT_ALLOWED_ORIGINS)
    origins = [item.strip() for item in value.split(",") if item.strip()]
    for origin in origins:
        if "*" in origin:
            raise ValueError("Wildcard '*' is not allowed in AGENTOPS_ALLOWED_ORIGINS")
    return origins or list(DEFAULT_ALLOWED_ORIGINS)


@dataclass
class AppSettings:
    """Runtime settings read freshly from process environment variables."""

    use_vertexai: bool = True
    gcp_project: str | None = None
    gcp_location: str = "us-central1"
    gemini_api_key: str | None = field(default=None, repr=False)
    api_token: str | None = field(default=None, repr=False)
    github_webhook_secret: str | None = field(default=None, repr=False)
    allowed_origins: list[str] = field(default_factory=lambda: list(DEFAULT_ALLOWED_ORIGINS))
    host: str = "127.0.0.1"
    port: int = 8000
    rate_limit_rpm: int = 60
    runs_log_path: Path = field(default_factory=lambda: REPO_ROOT / ".agentops" / "runs.jsonl")
    default_demo: bool = False

    def __post_init__(self) -> None:
        self.gcp_project = _optional_str(self.gcp_project)
        self.gemini_api_key = _optional_str(self.gemini_api_key)
        self.api_token = _optional_str(self.api_token)
        self.github_webhook_secret = _optional_str(self.github_webhook_secret)
        self.runs_log_path = Path(self.runs_log_path)
        for origin in self.allowed_origins:
            if "*" in origin:
                raise ValueError("Wildcard '*' is not allowed in allowed_origins")


def get_settings() -> AppSettings:
    """Read current settings directly from `os.environ` without caching secrets."""
    raw_log = _optional_str(os.environ.get("AGENTOPS_RUNS_LOG"))
    runs_log_path = Path(raw_log).expanduser() if raw_log else REPO_ROOT / ".agentops" / "runs.jsonl"

    return AppSettings(
        use_vertexai=_parse_bool(os.environ.get("GOOGLE_GENAI_USE_VERTEXAI"), default=True),
        gcp_project=_optional_str(os.environ.get("GOOGLE_CLOUD_PROJECT")),
        gcp_location=_optional_str(os.environ.get("GOOGLE_CLOUD_LOCATION")) or "us-central1",
        gemini_api_key=_optional_str(os.environ.get("GEMINI_API_KEY")),
        api_token=_optional_str(os.environ.get("AGENTOPS_API_TOKEN")),
        github_webhook_secret=_optional_str(os.environ.get("GITHUB_WEBHOOK_SECRET")),
        allowed_origins=_parse_allowed_origins(os.environ.get("AGENTOPS_ALLOWED_ORIGINS")),
        host=_optional_str(os.environ.get("AGENTOPS_HOST")) or "127.0.0.1",
        port=_parse_int(os.environ.get("AGENTOPS_PORT"), default=8000, name="AGENTOPS_PORT", minimum=1, maximum=65535),
        rate_limit_rpm=_parse_int(
            os.environ.get("AGENTOPS_RATE_LIMIT_RPM"),
            default=60,
            name="AGENTOPS_RATE_LIMIT_RPM",
            minimum=1,
            maximum=100_000,
        ),
        runs_log_path=runs_log_path,
        default_demo=_parse_bool(os.environ.get("AGENTOPS_DEFAULT_DEMO"), default=False),
    )


def _read_yaml_mapping(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {path.name}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected YAML mapping in {path.name}")
    return raw


def load_models_catalog(root: Path | None = None) -> ModelsCatalog:
    """Load and validate `config/models.yaml`."""
    base = (root or REPO_ROOT).resolve()
    path = resolve_within(base, "config/models.yaml")
    return ModelsCatalog.model_validate(_read_yaml_mapping(path))


def load_environment(name: str, root: Path | None = None) -> EnvironmentProfile:
    """Load and validate `environments/<name>.yaml`."""
    safe_name = validate_safe_name(name, kind="environment")
    base = (root or REPO_ROOT).resolve()
    env_dir = base / "environments"
    path = resolve_within(env_dir, f"{safe_name}.yaml")
    profile = EnvironmentProfile.model_validate(_read_yaml_mapping(path))
    if profile.name != safe_name:
        raise ValueError(
            f"Environment file '{safe_name}.yaml' declares mismatched name '{profile.name}'"
        )
    return profile


def list_environments(root: Path | None = None) -> list[EnvironmentProfile]:
    """List all validated environment profiles sorted by name."""
    base = (root or REPO_ROOT).resolve()
    env_dir = base / "environments"
    if not env_dir.is_dir():
        return []
    return [
        load_environment(path.stem, root=base)
        for path in sorted(env_dir.glob("*.yaml"))
        if path.is_file()
    ]


def load_bot(name: str, root: Path | None = None) -> BotDefinition:
    """Load and validate `bots/<name>.yaml`."""
    safe_name = validate_safe_name(name, kind="bot")
    base = (root or REPO_ROOT).resolve()
    bots_dir = base / "bots"
    path = resolve_within(bots_dir, f"{safe_name}.yaml")
    bot = BotDefinition.model_validate(_read_yaml_mapping(path))
    if bot.name != safe_name:
        raise ValueError(f"Bot file '{safe_name}.yaml' declares mismatched name '{bot.name}'")
    return bot


def list_bots(root: Path | None = None) -> list[BotDefinition]:
    """List all validated declarative bots sorted by name."""
    base = (root or REPO_ROOT).resolve()
    bots_dir = base / "bots"
    if not bots_dir.is_dir():
        return []
    return [
        load_bot(path.stem, root=base)
        for path in sorted(bots_dir.glob("*.yaml"))
        if path.is_file()
    ]


def resolve_tier(
    tier_name: str,
    catalog: ModelsCatalog | None = None,
    root: Path | None = None,
) -> tuple[str, ModelTierConfig]:
    """Resolve a tier name from the catalog, raising `ValueError` if unknown."""
    cat = catalog if catalog is not None else load_models_catalog(root=root)
    if tier_name not in cat.tiers:
        available = ", ".join(sorted(cat.tiers.keys()))
        raise ValueError(f"Unknown model tier {tier_name!r}; available: {available}")
    return tier_name, cat.tiers[tier_name]
