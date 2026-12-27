"""Sensitive-data redaction, structured JSON logging, and cost accounting."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agentops.config import resolve_tier
from agentops.schemas import ModelsCatalog, ModelTierConfig, RunReceipt, TokenUsageRecord

_SENSITIVE_KEY_RE = re.compile(
    r"(secret|password|authorization|api_key|apikey|cookie|credential|private_key)",
    re.IGNORECASE,
)
_SAFE_TOKEN_METRIC_RE = re.compile(
    r"\Atokens\Z"
    r"|(?:^|_)(?:input|output|cached_input|cached|total|thought|thoughts|prompt|candidate|candidates|tool_use_prompt|max)_tokens\Z"
    r"|(?:^|_)token_(?:count|usage|totals?)\Z",
    re.IGNORECASE,
)

_SECRET_VALUE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(Bearer\s+)[^\s\"'`\n\r}]+"), r"\1[REDACTED]"),
    (re.compile(r"AIza[0-9A-Za-z_-]{20,}"), "[REDACTED]"),
    (re.compile(r"gh[pousr]_[0-9A-Za-z_]{10,}"), "[REDACTED]"),
    (re.compile(r"github_pat_[0-9A-Za-z_]{10,}"), "[REDACTED]"),
)
_RUN_ID_RE = re.compile(r"\A[a-f0-9_-]{4,64}\Z")

_SEVERITY_TO_LEVEL: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "NOTICE": logging.INFO,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
    "ALERT": logging.CRITICAL,
    "EMERGENCY": logging.CRITICAL,
}


def _is_sensitive_key(key: str) -> bool:
    if _SENSITIVE_KEY_RE.search(key):
        return True
    lowered = key.lower()
    if "token" in lowered and not _SAFE_TOKEN_METRIC_RE.search(lowered):
        return True
    return False


def _redact_str(text: str) -> str:
    masked = text
    for pattern, replacement in _SECRET_VALUE_PATTERNS:
        masked = pattern.sub(replacement, masked)
    return masked


def redact_sensitive(data: Any) -> Any:
    """Recursively mask sensitive dictionary keys and known secret token patterns."""
    if isinstance(data, dict):
        result: dict[Any, Any] = {}
        for key, value in data.items():
            if _is_sensitive_key(str(key)):
                result[key] = "[REDACTED]"
            else:
                result[key] = redact_sensitive(value)
        return result
    if isinstance(data, list):
        return [redact_sensitive(item) for item in data]
    if isinstance(data, tuple):
        return tuple(redact_sensitive(item) for item in data)
    if isinstance(data, set):
        return [redact_sensitive(item) for item in sorted(data, key=str)]
    if isinstance(data, str):
        return _redact_str(data)
    if hasattr(data, "model_dump") and callable(data.model_dump):
        return redact_sensitive(data.model_dump())
    return data


def log_json(severity: str, message: str, **fields: Any) -> str:
    """Emit a redacted Google Cloud Logging-compatible JSON entry."""
    sev = severity.upper()
    entry: dict[str, Any] = {
        "severity": sev,
        "message": _redact_str(str(message)),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    for key, value in fields.items():
        if _is_sensitive_key(key):
            entry[key] = "[REDACTED]"
        else:
            entry[key] = redact_sensitive(value)

    serialized = json.dumps(entry, default=str, ensure_ascii=False)
    level = _SEVERITY_TO_LEVEL.get(sev, logging.INFO)
    logging.getLogger("agentops").log(level, serialized)
    return serialized


def calculate_cost_usd(
    tier_cfg: ModelTierConfig,
    input_tokens: int,
    output_tokens: int,
    cached_input_tokens: int = 0,
) -> float:
    """Calculate USD cost for a call using flex pricing when `service_tier == 'flex'`."""
    pricing = tier_cfg.flex_pricing if tier_cfg.service_tier == "flex" else tier_cfg.standard_pricing
    total_in = max(0, int(input_tokens))
    cached_in = min(total_in, max(0, int(cached_input_tokens)))
    billable_in = max(0, total_in - cached_in)
    out = max(0, int(output_tokens))

    cost = (
        (billable_in / 1_000_000.0) * pricing.input_per_1m
        + (cached_in / 1_000_000.0) * pricing.cached_input_per_1m
        + (out / 1_000_000.0) * pricing.output_per_1m
    )
    return round(cost, 8)


class BudgetExceededError(RuntimeError):
    """Raised when a workflow or bot run exceeds its configured token or USD cost budget."""


class CostTracker:
    """Accumulates per-step token usage and estimated USD cost for a single run."""

    def __init__(
        self,
        catalog: ModelsCatalog,
        *,
        max_tokens: int | None = None,
        max_cost_usd: float | None = None,
    ) -> None:
        self.catalog = catalog
        self.max_tokens = int(max_tokens) if max_tokens is not None else None
        self.max_cost_usd = float(max_cost_usd) if max_cost_usd is not None else None
        self.records: list[TokenUsageRecord] = []

    def is_budget_exceeded(self) -> str | None:
        """Return a descriptive reason if accumulated usage meets or exceeds a cap, else None."""
        total_tokens = sum(r.input_tokens + r.output_tokens for r in self.records)
        if self.max_tokens is not None and total_tokens >= self.max_tokens:
            return f"Token budget exceeded ({total_tokens} >= {self.max_tokens})"
        total_cost = sum(r.estimated_cost_usd for r in self.records)
        if self.max_cost_usd is not None and total_cost >= self.max_cost_usd:
            return f"Cost budget exceeded (${total_cost:.6f} >= ${self.max_cost_usd:.6f})"
        return None

    def check_budget(self) -> None:
        """Raise `BudgetExceededError` if this run has already exhausted its token or cost budget."""
        reason = self.is_budget_exceeded()
        if reason is not None:
            raise BudgetExceededError(reason)

    def record(
        self,
        *,
        step: str,
        tier: str,
        input_tokens: int,
        output_tokens: int,
        cached_input_tokens: int = 0,
        latency_ms: float = 0.0,
        demo: bool = False,
        service_tier_override: str | None = None,
        model_override: str | None = None,
    ) -> TokenUsageRecord:
        resolved_tier, tier_cfg = resolve_tier(tier, catalog=self.catalog)
        effective_model = (model_override or "").strip() or tier_cfg.model
        effective_service_tier = service_tier_override or tier_cfg.service_tier
        pricing_cfg = (
            tier_cfg.model_copy(update={"service_tier": effective_service_tier})
            if service_tier_override and service_tier_override != tier_cfg.service_tier
            else tier_cfg
        )
        total_in = max(0, int(input_tokens))
        cached_in = min(total_in, max(0, int(cached_input_tokens)))
        out = max(0, int(output_tokens))
        cost = calculate_cost_usd(pricing_cfg, total_in, out, cached_in)

        rec = TokenUsageRecord(
            step=step,
            tier=resolved_tier,
            model=effective_model,
            service_tier=effective_service_tier,
            input_tokens=total_in,
            cached_input_tokens=cached_in,
            output_tokens=out,
            latency_ms=round(max(0.0, float(latency_ms)), 2),
            estimated_cost_usd=cost,
            demo=demo,
        )
        self.records.append(rec)
        return rec

    def totals(self) -> dict[str, int | float]:
        total_in = sum(r.input_tokens for r in self.records)
        total_cached = sum(r.cached_input_tokens for r in self.records)
        total_out = sum(r.output_tokens for r in self.records)
        total_cost = round(sum(r.estimated_cost_usd for r in self.records), 8)
        discount_factor = 1.0 - (self.catalog.committed_spend_discount_pct / 100.0)
        total_cost_sp = round(total_cost * discount_factor, 8)
        return {
            "total_input_tokens": total_in,
            "total_cached_input_tokens": total_cached,
            "total_output_tokens": total_out,
            "total_cost_usd": total_cost,
            "total_cost_with_sp_usd": total_cost_sp,
            "committed_spend_discount_pct": self.catalog.committed_spend_discount_pct,
            "step_count": len(self.records),
        }

    def to_dicts(self) -> list[dict[str, Any]]:
        return [record.model_dump() for record in self.records]


def append_run_receipt(receipt: RunReceipt, log_path: Path) -> None:
    """Append a redacted JSONL receipt record to `log_path`."""
    target = Path(log_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = redact_sensitive(receipt.model_dump())
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def load_run_receipts(log_path: Path) -> list[RunReceipt]:
    """Load persisted `RunReceipt` records from a JSONL file."""
    target = Path(log_path)
    if not target.is_file():
        return []
    receipts: list[RunReceipt] = []
    with target.open("r", encoding="utf-8") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                receipts.append(RunReceipt.model_validate_json(line))
            except Exception as exc:
                log_json(
                    "WARNING",
                    "Skipping malformed run receipt line",
                    line_no=line_no,
                    error_type=type(exc).__name__,
                )
    return receipts


def get_run_receipt(run_id: str, log_path: Path) -> RunReceipt | None:
    """Return the latest `RunReceipt` matching `run_id`, or `None` if invalid or absent."""
    if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id):
        return None
    for receipt in reversed(load_run_receipts(log_path)):
        if receipt.run_id == run_id:
            return receipt
    return None


def summarize_receipts(
    receipts: list[RunReceipt],
    baseline_monthly_usd: float | None = None,
    projected_runs_per_month: int = 1000,
) -> dict[str, Any]:
    """Aggregate run receipts into totals, breakdowns, and monthly projections."""
    total_runs = len(receipts)
    runs_per_month = max(0, int(projected_runs_per_month))

    total_in = sum(r.total_input_tokens for r in receipts)
    total_cached = sum(r.total_cached_input_tokens for r in receipts)
    total_out = sum(r.total_output_tokens for r in receipts)
    total_cost = round(sum(r.total_cost_usd for r in receipts), 8)
    total_cost_sp = round(sum(r.total_cost_with_sp_usd for r in receipts), 8)

    avg_cost = round(total_cost / total_runs, 8) if total_runs else 0.0
    avg_cost_sp = round(total_cost_sp / total_runs, 8) if total_runs else 0.0
    projected_monthly = round(avg_cost * runs_per_month, 4)
    projected_monthly_sp = round(avg_cost_sp * runs_per_month, 4)

    by_workflow: dict[str, dict[str, Any]] = {}
    by_tier: dict[str, dict[str, Any]] = {}

    for receipt in receipts:
        wf_bucket = by_workflow.setdefault(
            receipt.workflow,
            {"runs": 0, "total_cost_usd": 0.0, "total_cost_with_sp_usd": 0.0},
        )
        wf_bucket["runs"] += 1
        wf_bucket["total_cost_usd"] = round(wf_bucket["total_cost_usd"] + receipt.total_cost_usd, 8)
        wf_bucket["total_cost_with_sp_usd"] = round(
            wf_bucket["total_cost_with_sp_usd"] + receipt.total_cost_with_sp_usd, 8
        )

        for step in receipt.steps:
            tier_bucket = by_tier.setdefault(
                step.tier,
                {
                    "steps": 0,
                    "input_tokens": 0,
                    "cached_input_tokens": 0,
                    "output_tokens": 0,
                    "total_cost_usd": 0.0,
                },
            )
            tier_bucket["steps"] += 1
            tier_bucket["input_tokens"] += step.input_tokens
            tier_bucket["cached_input_tokens"] += step.cached_input_tokens
            tier_bucket["output_tokens"] += step.output_tokens
            tier_bucket["total_cost_usd"] = round(
                tier_bucket["total_cost_usd"] + step.estimated_cost_usd, 8
            )

    summary: dict[str, Any] = {
        "total_runs": total_runs,
        "completed_runs": sum(1 for r in receipts if r.status == "completed"),
        "awaiting_approval_runs": sum(1 for r in receipts if r.status == "awaiting_approval"),
        "failed_runs": sum(1 for r in receipts if r.status == "failed"),
        "demo_runs": sum(1 for r in receipts if r.mode == "demo"),
        "live_runs": sum(1 for r in receipts if r.mode == "live"),
        "total_input_tokens": total_in,
        "total_cached_input_tokens": total_cached,
        "total_output_tokens": total_out,
        "total_cost_usd": total_cost,
        "total_cost_with_sp_usd": total_cost_sp,
        "avg_cost_per_run_usd": avg_cost,
        "avg_cost_with_sp_per_run_usd": avg_cost_sp,
        "projected_runs_per_month": runs_per_month,
        "projected_monthly_cost_usd": projected_monthly,
        "projected_monthly_cost_with_sp_usd": projected_monthly_sp,
        "by_workflow": by_workflow,
        "by_tier": by_tier,
        "baseline_monthly_usd": baseline_monthly_usd,
        "estimated_monthly_savings_usd": None,
        "estimated_savings_pct": None,
    }

    if baseline_monthly_usd is not None and baseline_monthly_usd > 0 and total_runs > 0:
        savings = round(baseline_monthly_usd - projected_monthly_sp, 4)
        savings_pct = round((savings / baseline_monthly_usd) * 100.0, 2)
        summary["estimated_monthly_savings_usd"] = savings
        summary["estimated_savings_pct"] = savings_pct

    return summary
