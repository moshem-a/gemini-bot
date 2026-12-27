"""Configuration loading, safe path resolution, and YAML catalog loaders."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from agentops.schemas import (
    BotDefinition,
    EnvironmentProfile,
    FleetManifest,
    FleetTarget,
    ModelsCatalog,
    ModelTierConfig,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SAFE_NAME_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,63}\Z")
BUCKET_NAME_RE = re.compile(r"\A[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]\Z")
DEFAULT_ALLOWED_SCRAPER_HOSTS = ["books.toscrape.com", "quotes.toscrape.com", "example.com"]
DEFAULT_ALLOWED_WEBHOOK_HOSTS = ["hooks.slack.com", "discord.com", "discordapp.com"]
DEFAULT_ALLOWED_ORIGINS = [
    "http://127.0.0.1:8000",
    "http://localhost:8000",
    "http://127.0.0.1:8001",
    "http://localhost:8001",
]


def load_dotenv_if_enabled(root: Path | None = None) -> bool:
    """Load `.env` without overriding existing variables unless disabled or running under pytest."""
    if os.environ.get("AGENTOPS_DISABLE_DOTENV") == "1" or "pytest" in sys.modules:
        return False
    env_path = (root or REPO_ROOT).resolve() / ".env"
    if not env_path.is_file():
        return False
    from dotenv import load_dotenv

    return bool(load_dotenv(env_path, override=False))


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


def _parse_allowed_scraper_hosts(value: str | None) -> list[str]:
    if value is None or not value.strip():
        return list(DEFAULT_ALLOWED_SCRAPER_HOSTS)
    hosts = [item.strip().lower().rstrip(".") for item in value.split(",") if item.strip()]
    for host in hosts:
        if "*" in host or any(ch.isspace() for ch in host) or "/" in host or "\\" in host:
            raise ValueError("Invalid or wildcard host in AGENTOPS_ALLOWED_SCRAPER_HOSTS")
    return hosts or list(DEFAULT_ALLOWED_SCRAPER_HOSTS)


@dataclass
class AppSettings:
    """Runtime settings read freshly from process environment variables."""

    use_vertexai: bool = True
    gcp_project: str | None = None
    gcp_location: str = "global"
    gemini_api_key: str | None = field(default=None, repr=False)
    api_token: str | None = field(default=None, repr=False)
    github_webhook_secret: str | None = field(default=None, repr=False)
    github_token: str | None = field(default=None, repr=False)
    default_repo: str | None = None
    allowed_origins: list[str] = field(default_factory=lambda: list(DEFAULT_ALLOWED_ORIGINS))
    allowed_scraper_hosts: list[str] = field(
        default_factory=lambda: list(DEFAULT_ALLOWED_SCRAPER_HOSTS)
    )
    host: str = "127.0.0.1"
    port: int = 8000
    rate_limit_rpm: int = 60
    runs_log_path: Path = field(default_factory=lambda: REPO_ROOT / ".agentops" / "runs.jsonl")
    default_demo: bool = False
    public_url: str | None = None
    enable_a2a: bool = True
    oidc_audience: str | None = None
    allowed_oidc_emails: list[str] = field(default_factory=list)
    trust_cloudrun_iam: bool = False
    trace_to_cloud: bool = False
    state_bucket: str | None = None
    allowed_webhook_hosts: list[str] = field(
        default_factory=lambda: list(DEFAULT_ALLOWED_WEBHOOK_HOSTS)
    )
    notify_webhook_url: str | None = field(default=None, repr=False)
    role_map: dict[str, list[str]] = field(default_factory=dict)
    scheduler_project: str | None = None
    scheduler_location: str = "us-central1"
    scheduler_invoker_sa: str | None = None

    def __post_init__(self) -> None:
        self.gcp_project = _optional_str(self.gcp_project)
        self.gemini_api_key = _optional_str(self.gemini_api_key)
        self.api_token = _optional_str(self.api_token)
        self.github_webhook_secret = _optional_str(self.github_webhook_secret)
        self.github_token = _optional_str(self.github_token)
        self.default_repo = _optional_str(self.default_repo)
        self.public_url = _optional_str(self.public_url)
        if self.public_url:
            self.public_url = self.public_url.rstrip("/")
        self.oidc_audience = _optional_str(self.oidc_audience)
        if self.oidc_audience:
            self.oidc_audience = self.oidc_audience.rstrip("/")
        cleaned_emails: list[str] = []
        for email in self.allowed_oidc_emails:
            norm_email = email.strip().lower()
            if norm_email:
                if "*" in norm_email:
                    raise ValueError("Wildcard '*' is not allowed in allowed_oidc_emails")
                cleaned_emails.append(norm_email)
        self.allowed_oidc_emails = cleaned_emails
        self.runs_log_path = Path(self.runs_log_path)
        for origin in self.allowed_origins:
            if "*" in origin:
                raise ValueError("Wildcard '*' is not allowed in allowed_origins")
        cleaned_hosts: list[str] = []
        for host in self.allowed_scraper_hosts:
            normalized = host.strip().lower().rstrip(".")
            if not normalized:
                continue
            if "*" in normalized:
                raise ValueError("Wildcard '*' is not allowed in allowed_scraper_hosts")
            cleaned_hosts.append(normalized)
        self.allowed_scraper_hosts = cleaned_hosts
        self.state_bucket = _optional_str(self.state_bucket)
        if self.state_bucket and not BUCKET_NAME_RE.match(self.state_bucket):
            raise ValueError("Invalid AGENTOPS_STATE_BUCKET name")
        self.notify_webhook_url = _optional_str(self.notify_webhook_url)
        self.scheduler_project = _optional_str(self.scheduler_project)
        self.scheduler_location = _optional_str(self.scheduler_location) or "us-central1"
        self.scheduler_invoker_sa = _optional_str(self.scheduler_invoker_sa)
        cleaned_wh: list[str] = []
        for host in self.allowed_webhook_hosts:
            norm = host.strip().lower().rstrip(".")
            if not norm:
                continue
            if "*" in norm or "/" in norm or "\\" in norm or any(ch.isspace() for ch in norm):
                raise ValueError("Invalid or wildcard host in allowed_webhook_hosts")
            cleaned_wh.append(norm)
        self.allowed_webhook_hosts = cleaned_wh


def get_settings() -> AppSettings:
    """Read current settings directly from `os.environ` without caching secrets."""
    raw_log = _optional_str(os.environ.get("AGENTOPS_RUNS_LOG"))
    runs_log_path = Path(raw_log).expanduser() if raw_log else REPO_ROOT / ".agentops" / "runs.jsonl"
    github_token = _optional_str(os.environ.get("GITHUB_TOKEN")) or _optional_str(
        os.environ.get("GH_TOKEN")
    )

    return AppSettings(
        use_vertexai=_parse_bool(os.environ.get("GOOGLE_GENAI_USE_VERTEXAI"), default=True),
        gcp_project=_optional_str(os.environ.get("GOOGLE_CLOUD_PROJECT")),
        gcp_location=_optional_str(os.environ.get("GOOGLE_CLOUD_LOCATION")) or "global",
        gemini_api_key=_optional_str(os.environ.get("GEMINI_API_KEY")),
        api_token=_optional_str(os.environ.get("AGENTOPS_API_TOKEN")),
        github_webhook_secret=_optional_str(os.environ.get("GITHUB_WEBHOOK_SECRET")),
        github_token=github_token,
        default_repo=_optional_str(os.environ.get("AGENTOPS_DEFAULT_REPO")),
        allowed_origins=_parse_allowed_origins(os.environ.get("AGENTOPS_ALLOWED_ORIGINS")),
        allowed_scraper_hosts=_parse_allowed_scraper_hosts(
            os.environ.get("AGENTOPS_ALLOWED_SCRAPER_HOSTS")
        ),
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
        public_url=_optional_str(os.environ.get("AGENTOPS_PUBLIC_URL")),
        enable_a2a=_parse_bool(os.environ.get("AGENTOPS_ENABLE_A2A"), default=True),
        oidc_audience=_optional_str(os.environ.get("AGENTOPS_OIDC_AUDIENCE")),
        allowed_oidc_emails=[
            item.strip().lower()
            for item in (os.environ.get("AGENTOPS_ALLOWED_OIDC_EMAILS") or "").split(",")
            if item.strip()
        ],
        trust_cloudrun_iam=_parse_bool(os.environ.get("AGENTOPS_TRUST_CLOUDRUN_IAM"), default=False),
        trace_to_cloud=_parse_bool(os.environ.get("AGENTOPS_TRACE_TO_CLOUD"), default=False),
        state_bucket=_optional_str(os.environ.get("AGENTOPS_STATE_BUCKET")),
        allowed_webhook_hosts=_parse_allowed_webhook_hosts(
            os.environ.get("AGENTOPS_ALLOWED_WEBHOOK_HOSTS")
        ),
        notify_webhook_url=_optional_str(os.environ.get("AGENTOPS_NOTIFY_WEBHOOK_URL")),
        role_map=_parse_role_map(os.environ.get("AGENTOPS_ROLE_MAP")),
        scheduler_project=_optional_str(os.environ.get("AGENTOPS_SCHEDULER_PROJECT"))
        or _optional_str(os.environ.get("GOOGLE_CLOUD_PROJECT")),
        scheduler_location=_optional_str(os.environ.get("AGENTOPS_SCHEDULER_LOCATION")) or "us-central1",
        scheduler_invoker_sa=_optional_str(os.environ.get("AGENTOPS_SCHEDULER_INVOKER_SA")),
    )


def _parse_allowed_webhook_hosts(value: str | None) -> list[str]:
    if value is None or not value.strip():
        return list(DEFAULT_ALLOWED_WEBHOOK_HOSTS)
    hosts = [item.strip().lower().rstrip(".") for item in value.split(",") if item.strip()]
    for host in hosts:
        if "*" in host or any(ch.isspace() for ch in host) or "/" in host or "\\" in host:
            raise ValueError("Invalid or wildcard host in AGENTOPS_ALLOWED_WEBHOOK_HOSTS")
    return hosts or list(DEFAULT_ALLOWED_WEBHOOK_HOSTS)


def _parse_role_map(value: str | None) -> dict[str, list[str]]:
    """Parse `email=role1|role2,other=ops` (or JSON object) into a normalized RBAC mapping."""
    if not value or not value.strip():
        return {}
    raw = value.strip()
    mapping: dict[str, list[str]] = {}
    if raw.startswith("{"):
        import json as _json

        parsed = _json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("AGENTOPS_ROLE_MAP JSON must be an object")
        for principal, roles in parsed.items():
            key = str(principal).strip().lower()
            if not key:
                continue
            if isinstance(roles, str):
                role_list = [r.strip().lower() for r in re.split(r"[|,]", roles) if r.strip()]
            elif isinstance(roles, list):
                role_list = [str(r).strip().lower() for r in roles if str(r).strip()]
            else:
                raise ValueError("AGENTOPS_ROLE_MAP roles must be a list or string")
            mapping[key] = sorted(set(role_list))
        return mapping
    for entry in raw.split(","):
        item = entry.strip()
        if not item:
            continue
        principal, sep, roles_raw = item.partition("=")
        if not sep or not principal.strip():
            raise ValueError("Invalid entry in AGENTOPS_ROLE_MAP; expected email=role1|role2")
        mapping[principal.strip().lower()] = sorted(
            {r.strip().lower() for r in roles_raw.split("|") if r.strip()}
        )
    return mapping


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


def save_environment(env: EnvironmentProfile, root: Path | None = None) -> Path:
    """Validate and save an `EnvironmentProfile` to `environments/<name>.yaml`."""
    payload = env.model_dump() if isinstance(env, EnvironmentProfile) else env
    validated = EnvironmentProfile.model_validate(payload)
    safe_name = validate_safe_name(validated.name, kind="environment")
    base = (root or REPO_ROOT).resolve()
    env_dir = base / "environments"
    env_dir.mkdir(parents=True, exist_ok=True)
    path = resolve_within(env_dir, f"{safe_name}.yaml")
    serialized = yaml.safe_dump(
        validated.model_dump(mode="json", exclude_none=True),
        sort_keys=False,
        allow_unicode=True,
    )
    path.write_text(serialized, encoding="utf-8")
    if root is None and get_settings().state_bucket:
        from agentops.state_store import sync_file_up

        sync_file_up(path, f"environments/{safe_name}.yaml")
    return path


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


def save_bot(bot: BotDefinition, root: Path | None = None) -> Path:
    """Validate a `BotDefinition` (including environment and tier) and save to `bots/<name>.yaml`."""
    payload = bot.model_dump() if isinstance(bot, BotDefinition) else bot
    validated = BotDefinition.model_validate(payload)
    safe_name = validate_safe_name(validated.name, kind="bot")
    base = (root or REPO_ROOT).resolve()
    load_environment(validated.environment, root=base)
    resolve_tier_and_model(validated.model_tier, validated.model_override, root=base)
    bots_dir = base / "bots"
    bots_dir.mkdir(parents=True, exist_ok=True)
    path = resolve_within(bots_dir, f"{safe_name}.yaml")
    serialized = yaml.safe_dump(
        validated.model_dump(mode="json", exclude_none=True),
        sort_keys=False,
        allow_unicode=True,
    )
    path.write_text(serialized, encoding="utf-8")
    if root is None and get_settings().state_bucket:
        from agentops.state_store import sync_file_up

        sync_file_up(path, f"bots/{safe_name}.yaml")
    return path


def delete_bot(name: str, root: Path | None = None) -> None:
    """Delete a declarative bot file `bots/<name>.yaml`, raising `FileNotFoundError` if absent."""
    safe_name = validate_safe_name(name, kind="bot")
    base = (root or REPO_ROOT).resolve()
    path = resolve_within(base / "bots", f"{safe_name}.yaml")
    if not path.is_file():
        raise FileNotFoundError(f"Bot configuration not found: {safe_name}")
    path.unlink()
    if root is None and get_settings().state_bucket:
        from agentops.state_store import delete_remote_file

        delete_remote_file(f"bots/{safe_name}.yaml")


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


def resolve_tier_and_model(
    tier_name: str,
    model_override: str | None = None,
    *,
    catalog: ModelsCatalog | None = None,
    root: Path | None = None,
) -> tuple[str, ModelTierConfig]:
    """Resolve a tier and optional model override strictly within the tier's approved models."""
    resolved_name, tier_cfg = resolve_tier(tier_name, catalog=catalog, root=root)
    clean_override = (model_override or "").strip() if isinstance(model_override, str) else ""
    if not clean_override or clean_override == tier_cfg.model:
        return resolved_name, tier_cfg
    approved_models = {tier_cfg.model, *tier_cfg.alternatives}
    if clean_override not in approved_models:
        allowed = ", ".join(sorted(approved_models))
        raise ValueError(
            f"Model {clean_override!r} is not approved for tier {resolved_name!r}; allowed: {allowed}"
        )
    return resolved_name, tier_cfg.model_copy(update={"model": clean_override})


def load_fleet_manifest(root: Path | None = None) -> FleetManifest:
    """Load `fleets/scrapers.yaml` if present, otherwise return an empty `FleetManifest`."""
    base = (root or REPO_ROOT).resolve()
    path = resolve_within(base, "fleets/scrapers.yaml")
    if not path.is_file():
        return FleetManifest()
    return FleetManifest.model_validate(_read_yaml_mapping(path))


def list_fleet_targets(
    *, enabled_only: bool = False, root: Path | None = None
) -> list[FleetTarget]:
    """Return configured scraper fleet targets from `fleets/scrapers.yaml`."""
    manifest = load_fleet_manifest(root=root)
    if enabled_only:
        return [t for t in manifest.targets if t.enabled]
    return list(manifest.targets)


def save_fleet_manifest(manifest: FleetManifest, root: Path | None = None) -> Path:
    """Validate and save `fleets/scrapers.yaml`."""
    payload = manifest.model_dump() if isinstance(manifest, FleetManifest) else manifest
    validated = FleetManifest.model_validate(payload)
    base = (root or REPO_ROOT).resolve()
    path = resolve_within(base, "fleets/scrapers.yaml")
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = yaml.safe_dump(
        validated.model_dump(mode="json", exclude_none=True),
        sort_keys=False,
        allow_unicode=True,
    )
    path.write_text(serialized, encoding="utf-8")
    if root is None and get_settings().state_bucket:
        from agentops.state_store import sync_file_up

        sync_file_up(path, "fleets/scrapers.yaml")
    return path
