"""Command-line interface for AgentOps automations."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import sys
from typing import Any

import yaml

from agentops.config import (
    get_settings,
    list_bots,
    list_environments,
    list_fleet_targets,
    load_dotenv_if_enabled,
    load_environment,
    load_models_catalog,
    resolve_within,
    save_bot,
    validate_safe_name,
)
from agentops.cost import (
    CostTracker,
    append_run_receipt,
    get_run_receipt,
    load_run_receipts,
    redact_sensitive,
    summarize_receipts,
)
from agentops.runtime import (
    check_integrations,
    generate_bot_definition,
    make_run_receipt,
    run_declarative_bot,
    utc_now_iso,
)
from agentops.scheduler import sync_schedules
from agentops.schemas import RunReceipt
from agentops.tools import render_env_dockerfile
from agentops.workflows import (
    run_architect,
    run_ci_triage,
    run_pr_review,
    run_scraping_fleet,
    run_scraping_fleet_batch,
)

MAX_DIFF_BYTES = 262_144  # 256 KiB
_SECRET_REF_RE = re.compile(
    r"\Aprojects/([^/]+)/secrets/([A-Za-z0-9_-]+)/versions/([A-Za-z0-9_-]+)\Z"
)
_GCP_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_REPO_RE = re.compile(r"\A[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\Z")
_REF_RE = re.compile(r"\A[A-Za-z0-9._/-]{1,128}\Z")


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, default=str))


def _validate_repo(repo: str, flag: str = "--repo") -> str:
    clean = repo.strip()
    if not _REPO_RE.match(clean):
        raise ValueError(f"{flag} must be in owner/name format")
    return clean


def _validate_branch(branch: str, flag: str = "--branch") -> str:
    clean = branch.strip()
    if not clean or clean.startswith("/") or ".." in clean or not _REF_RE.match(clean):
        raise ValueError(f"{flag} must be a valid git ref name")
    return clean


def _format_gcloud_secret(env_var: str, secret_ref: str, project: str) -> str:
    match = _SECRET_REF_RE.match(secret_ref.strip())
    if match:
        ref_project, secret_name, version = match.groups()
        resolved_project = project if ref_project == "YOUR_PROJECT" else ref_project
        return f"{env_var}=projects/{resolved_project}/secrets/{secret_name}:{version}"
    resolved = secret_ref.replace("YOUR_PROJECT", project)
    return f"{env_var}={resolved}"


def _build_deploy_command(
    *, env_name: str, project: str, region: str, secrets: dict[str, str]
) -> str:
    service_name = f"agentops-{env_name.replace('_', '-')}"
    image = f"{region}-docker.pkg.dev/{project}/agentops/{service_name}:latest"
    env_vars = (
        f"GOOGLE_GENAI_USE_VERTEXAI=true,"
        f"GOOGLE_CLOUD_PROJECT={project},"
        f"GOOGLE_CLOUD_LOCATION=global"
    )
    parts = [
        "gcloud",
        "run",
        "deploy",
        service_name,
        f"--image={image}",
        f"--region={region}",
        f"--project={project}",
        "--min-instances=0",
        "--no-allow-unauthenticated",
        f"--set-env-vars={env_vars}",
    ]
    if secrets:
        secret_specs = ",".join(
            _format_gcloud_secret(k, v, project) for k, v in sorted(secrets.items())
        )
        parts.append(f"--set-secrets={secret_specs}")
    return " ".join(shlex.quote(part) for part in parts)


def _read_diff_file(diff_file: str) -> str:
    resolved = resolve_within(Path.cwd(), diff_file)
    if not resolved.is_file():
        raise FileNotFoundError(f"Diff file not found: {diff_file}")
    with resolved.open("rb") as handle:
        raw = handle.read(MAX_DIFF_BYTES + 1)
    if len(raw) > MAX_DIFF_BYTES:
        raise ValueError(f"Diff file exceeds maximum size of {MAX_DIFF_BYTES} bytes")
    return raw.decode("utf-8", errors="replace")


def _print_receipt(receipt: RunReceipt, *, as_json: bool) -> int:
    data = receipt.model_dump()
    if as_json:
        _print_json(data)
    else:
        mode_tag = "[DEMO]" if receipt.mode == "demo" else "[LIVE]"
        input_t = receipt.total_input_tokens
        output_t = receipt.total_output_tokens
        cached_t = receipt.total_cached_input_tokens
        total_t = input_t + output_t

        print(f"{mode_tag} {receipt.workflow} ({receipt.environment})")
        print(f"  Run ID     : {receipt.run_id}")
        print(f"  Status     : {receipt.status}")
        print(f"  Iterations : {receipt.iterations}")
        print(
            f"  Tokens     : {total_t:,} total "
            f"(in={input_t:,}, out={output_t:,}, cached={cached_t:,})"
        )
        print(
            f"  Cost (USD) : ${receipt.total_cost_usd:.6f} "
            f"(SP 10% off: ${receipt.total_cost_with_sp_usd:.6f})"
        )

        if receipt.status == "awaiting_approval":
            pending = receipt.hitl_pending_action or "privileged action"
            print(f"  Pending    : {pending}")
            print(
                f"  Next step  : Run `agentops approve {receipt.run_id}` "
                "(or re-run with --approve) to authorize and continue."
            )
        elif receipt.status == "failed" and receipt.error:
            print(f"  Error      : {redact_sensitive(str(receipt.error))}")

        output = receipt.output if isinstance(receipt.output, dict) else {}
        summary = (
            output.get("summary")
            or (
                output["verdict"].get("summary")
                if isinstance(output.get("verdict"), dict)
                else None
            )
            or (
                output["plan"].get("summary")
                if isinstance(output.get("plan"), dict)
                else None
            )
            or (
                output["verification"].get("details")
                if isinstance(output.get("verification"), dict)
                else None
            )
            or (
                output["diagnosis"].get("root_cause")
                if isinstance(output.get("diagnosis"), dict)
                else None
            )
        )
        if isinstance(summary, str) and summary.strip():
            print(f"  Summary    : {redact_sensitive(summary.strip())}")

        if output.get("stop_reason"):
            print(f"  Stop reason: {output['stop_reason']}")

        if output.get("adr_path"):
            print(f"  ADR path   : {output['adr_path']}")

        pr_url = output.get("pr_url")
        if not pr_url and isinstance(output.get("verification"), dict):
            pr_url = output["verification"].get("pr_url")
        if pr_url:
            print(f"  PR URL     : {redact_sensitive(str(pr_url))}")

        if output.get("issue_url"):
            print(f"  Issue URL  : {redact_sensitive(str(output['issue_url']))}")

        reviews_posted = output.get("reviews_posted")
        if isinstance(reviews_posted, list) and reviews_posted:
            print(f"  Reviews    : {len(reviews_posted)} posted")
            for review in reviews_posted:
                if isinstance(review, dict):
                    event = review.get("effective_event") or review.get("event") or "COMMENT"
                    url = review.get("review_url") or review.get("html_url") or review.get("url")
                    if url:
                        print(f"    - {event}: {redact_sensitive(str(url))}")
                    else:
                        print(f"    - {event}")
                else:
                    print(f"    - {redact_sensitive(str(review))}")

        commits_pushed = output.get("commits_pushed")
        if isinstance(commits_pushed, list) and commits_pushed:
            print(f"  Commits    : {len(commits_pushed)} pushed")
            for commit in commits_pushed:
                if isinstance(commit, dict):
                    ref = commit.get("html_url") or commit.get("url") or commit.get("sha") or ""
                    print(f"    - {redact_sensitive(str(ref))}")
                else:
                    print(f"    - {redact_sensitive(str(commit))}")

        if isinstance(output.get("response"), str) and output["response"].strip():
            print("\n" + redact_sensitive(output["response"].strip()))

    return 0 if receipt.status in {"completed", "awaiting_approval"} else 1


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = get_settings()
    integrations = asyncio.run(check_integrations(cfg))
    gh = integrations.get("github") if isinstance(integrations, dict) else {}
    gm = integrations.get("gemini") if isinstance(integrations, dict) else {}
    payload = {
        "github": redact_sensitive(gh or {}),
        "gemini": redact_sensitive(gm or {}),
        "default_repo": cfg.default_repo,
    }
    if args.as_json:
        _print_json(payload)
        return 0

    gh_data = payload["github"]
    gm_data = payload["gemini"]
    print("AgentOps Integration Status")
    if gh_data.get("connected"):
        login = gh_data.get("login")
        repo_flag = gh_data.get("repo_accessible")
        suffix = f" (@{login})" if login else ""
        if repo_flag is True:
            suffix += " [default repo accessible]"
        elif repo_flag is False:
            suffix += " [default repo inaccessible]"
        print(f"  GitHub       : connected{suffix}")
    else:
        reason = gh_data.get("reason") or "not configured"
        print(f"  GitHub       : disconnected ({reason})")

    if gm_data.get("connected"):
        backend = gm_data.get("backend") or ("vertexai" if cfg.use_vertexai else "api_key")
        detail = ""
        if gm_data.get("project"):
            detail = f", project={gm_data['project']}"
            if gm_data.get("location"):
                detail += f", location={gm_data['location']}"
        print(f"  Gemini       : connected ({backend}{detail})")
    else:
        reason = gm_data.get("reason") or "not configured"
        print(f"  Gemini       : disconnected ({reason})")

    print(f"  Default repo : {cfg.default_repo or '(unset)'}")
    return 0


def _cmd_create_bot(args: argparse.Namespace) -> int:
    description = args.from_prompt.strip()
    if not description:
        raise ValueError("--from-prompt must be non-empty")
    validate_safe_name(args.env, kind="environment")
    validate_safe_name(args.tier, kind="model tier")
    repo = _validate_repo(args.repo) if args.repo else None
    cfg = get_settings()
    demo = bool(args.demo or cfg.default_demo)
    bot, cost = asyncio.run(
        generate_bot_definition(
            description,
            repo=repo,
            environment=args.env,
            model_tier=args.tier,
            demo=demo,
        )
    )
    saved_path: Path | None = None
    if args.save:
        saved_path = save_bot(bot)

    if args.as_json:
        _print_json(
            {
                "bot": bot.model_dump(),
                "cost": cost,
                "saved_to": str(saved_path) if saved_path else None,
            }
        )
        return 0

    rendered = yaml.safe_dump(
        bot.model_dump(exclude_none=True),
        sort_keys=False,
        allow_unicode=True,
    )
    print(rendered.rstrip())
    if saved_path is not None:
        print(f"\nSaved bot to {saved_path}")
    return 0


def _cmd_approve(args: argparse.Namespace) -> int:
    cfg = get_settings()
    receipt = get_run_receipt(args.run_id, cfg.runs_log_path)
    if receipt is None:
        raise FileNotFoundError(f"Run not found: {args.run_id}")
    if receipt.status != "awaiting_approval":
        raise ValueError(
            f"Run {args.run_id} is not awaiting approval (status={receipt.status})"
        )

    out = dict(receipt.output) if isinstance(receipt.output, dict) else {}
    if args.reject:
        rejected = make_run_receipt(
            workflow_name=receipt.workflow,
            env_name=receipt.environment,
            mode=receipt.mode,
            status="failed",
            started_at=utc_now_iso(),
            tracker=CostTracker(load_models_catalog()),
            output={**out, "rejected_run_id": args.run_id, "stop_reason": "rejected"},
            iterations=receipt.iterations,
            error="Rejected by operator",
            persist=False,
        )
        append_run_receipt(rejected, cfg.runs_log_path)
        return _print_receipt(rejected, as_json=args.as_json)

    if receipt.workflow == "scraping_fleet":
        resumed = asyncio.run(
            run_scraping_fleet(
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
            )
        )
    elif receipt.workflow == "architect":
        resumed = asyncio.run(
            run_architect(
                component_name=str(out["component_name"]),
                requirements=str(out.get("requirements") or "Approved ADR PR"),
                environment=receipt.environment,
                demo=(receipt.mode == "demo"),
                repo=out.get("repo"),
                branch=out.get("branch") or "main",
                open_pr=True,
                approved=True,
            )
        )
    elif receipt.workflow == "bot":
        resumed = asyncio.run(
            run_declarative_bot(
                str(out["bot_name"]),
                str(out.get("prompt") or "Approved run"),
                demo=(receipt.mode == "demo"),
                approved=True,
                repo_override=out.get("repo"),
                url_override=out.get("target_url"),
            )
        )
    else:
        raise ValueError(f"Unsupported workflow for approval: {receipt.workflow}")

    return _print_receipt(resumed, as_json=args.as_json)


def _cmd_list_envs(args: argparse.Namespace) -> int:
    envs = list_environments()
    if args.as_json:
        _print_json({"environments": [env.model_dump() for env in envs]})
        return 0
    if not envs:
        print("No environments found.")
        return 0
    print(f"Environments ({len(envs)}):")
    for env in envs:
        tier = getattr(env, "model_tier_default", "fast")
        base = getattr(env, "base_image", "")
        print(f"  - {env.name}: base={base}, default_tier={tier}")
    return 0


def _cmd_list_bots(args: argparse.Namespace) -> int:
    bots = list_bots()
    if args.as_json:
        _print_json({"bots": [bot.model_dump() for bot in bots]})
        return 0
    if not bots:
        print("No bots found.")
        return 0
    print(f"Bots ({len(bots)}):")
    for bot in bots:
        env_name = getattr(bot, "environment", "")
        tier = getattr(bot, "model_tier", "")
        cron = getattr(bot, "schedule_cron", None) or "on-demand"
        print(f"  - {bot.name}: env={env_name}, tier={tier}, schedule={cron}")
    return 0


def _cmd_list_models(args: argparse.Namespace) -> int:
    catalog = load_models_catalog()
    data = catalog.model_dump()
    if args.as_json:
        _print_json(data)
        return 0
    print(
        f"Models catalog (default_tier={catalog.default_tier}, "
        f"SP discount={catalog.committed_spend_discount_pct:.1f}%):"
    )
    tiers = getattr(catalog, "tiers", {}) or {}
    for tier_name, tier_cfg in tiers.items():
        std = tier_cfg.standard_pricing
        flx = tier_cfg.flex_pricing
        print(
            f"  - {tier_name}: {tier_cfg.model} "
            f"[thinking={tier_cfg.thinking_level}, tier={tier_cfg.service_tier}] "
            f"std=${std.input_per_1m:.2f}/${std.output_per_1m:.2f} "
            f"flex=${flx.input_per_1m:.2f}/${flx.output_per_1m:.2f} per 1M"
        )
    return 0


def _cmd_build_env(args: argparse.Namespace) -> int:
    validate_safe_name(args.env_name, kind="environment")
    if not _GCP_ID_RE.match(args.project):
        raise ValueError("Invalid --project identifier")
    if not _GCP_ID_RE.match(args.region):
        raise ValueError("Invalid --region identifier")
    env = load_environment(args.env_name)
    dockerfile = render_env_dockerfile(env)
    written_path: str | None = None
    if args.write:
        dest = resolve_within(Path.cwd(), args.write)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(dockerfile, encoding="utf-8")
        written_path = str(dest)

    env_secrets = dict(getattr(env, "secrets", {}) or {})
    deploy_cmd = _build_deploy_command(
        env_name=env.name,
        project=args.project,
        region=args.region,
        secrets=env_secrets,
    )
    if args.as_json:
        _print_json(
            {
                "environment": env.name,
                "written_to": written_path,
                "dockerfile": dockerfile,
                "deploy_command": deploy_cmd,
            }
        )
        return 0

    if written_path:
        print(f"Wrote Dockerfile to {written_path}")
    else:
        print(dockerfile.rstrip())
    print("\nDeploy command:")
    print(f"  {deploy_cmd}")
    return 0


def _cmd_run_architect(args: argparse.Namespace) -> int:
    validate_safe_name(args.env, kind="environment")
    repo = _validate_repo(args.repo) if args.repo else None
    branch = _validate_branch(args.branch)
    cfg = get_settings()
    demo = bool(args.demo or cfg.default_demo)
    receipt = asyncio.run(
        run_architect(
            component_name=args.component,
            requirements=args.requirements,
            environment=args.env,
            demo=demo,
            model_override=args.model,
            refine_passes=args.refine_passes,
            write_adr=bool(args.write_adr),
            repo=repo,
            branch=branch,
            open_pr=bool(args.open_pr),
            approved=bool(args.approve),
        )
    )
    return _print_receipt(receipt, as_json=args.as_json)


def _cmd_run_pr_review(args: argparse.Namespace) -> int:
    validate_safe_name(args.env, kind="environment")
    cfg = get_settings()
    raw_repo = args.repo or cfg.default_repo or "client/demo-repo"
    repo = _validate_repo(raw_repo)
    if args.pr <= 0:
        raise ValueError("--pr must be a positive integer")
    if args.max_iterations <= 0:
        raise ValueError("--max-iterations must be a positive integer")
    diff_override = _read_diff_file(args.diff_file) if args.diff_file else None
    demo = bool(args.demo or cfg.default_demo)
    receipt = asyncio.run(
        run_pr_review(
            repo=repo,
            pr_number=args.pr,
            environment=args.env,
            max_iterations=args.max_iterations,
            reviewer_tier_override=args.reviewer_tier,
            model_override=args.model,
            max_cost_usd=args.max_cost_usd,
            diff_override=diff_override,
            demo=demo,
            post_review=not bool(args.no_post_review),
            push_fixes=not bool(args.no_push_fixes),
        )
    )
    return _print_receipt(receipt, as_json=args.as_json)


def _cmd_run_scraping_fleet(args: argparse.Namespace) -> int:
    validate_safe_name(args.scraper, kind="scraper")
    validate_safe_name(args.env, kind="environment")
    repo = _validate_repo(args.repo) if args.repo else None
    branch = _validate_branch(args.branch)
    cfg = get_settings()
    demo = bool(args.demo or cfg.default_demo)
    receipt = asyncio.run(
        run_scraping_fleet(
            scraper_name=args.scraper,
            environment=args.env,
            approved=bool(args.approve),
            simulate_failure=not bool(args.healthy),
            demo=demo,
            repo=repo,
            target_url=args.url,
            selector=args.selector,
            target_file=args.target_file,
            branch=branch,
            open_issue_on_failure=bool(args.open_issue),
            deploy_workflow=args.deploy_workflow,
            dev_verify_url=args.dev_verify_url,
        )
    )
    return _print_receipt(receipt, as_json=args.as_json)


def _cmd_run_fleet(args: argparse.Namespace) -> int:
    cfg = get_settings()
    names = [n.strip() for n in args.targets.split(",") if n.strip()] if args.targets else None
    receipt = asyncio.run(
        run_scraping_fleet_batch(
            target_names=names,
            approved=bool(args.approve),
            demo=bool(args.demo or cfg.default_demo),
        )
    )
    return _print_receipt(receipt, as_json=args.as_json)


def _cmd_run_ci_triage(args: argparse.Namespace) -> int:
    cfg = get_settings()
    repo = _validate_repo(args.repo) if args.repo else None
    receipt = asyncio.run(
        run_ci_triage(
            repo=repo,
            branch=_validate_branch(args.branch),
            environment=args.env,
            workflow_run_id=args.run_id if args.run_id else None,
            log_excerpt=args.log_excerpt,
            open_issue=bool(args.open_issue),
            open_pr=bool(args.open_pr),
            approved=bool(args.approve),
            demo=bool(args.demo or cfg.default_demo),
        )
    )
    return _print_receipt(receipt, as_json=args.as_json)


def _cmd_list_fleet(args: argparse.Namespace) -> int:
    targets = list_fleet_targets()
    if args.as_json:
        _print_json({"targets": [t.model_dump() for t in targets]})
        return 0
    print(f"Fleet scraper targets ({len(targets)}):")
    for t in targets:
        print(f"  - {t.name} [{'enabled' if t.enabled else 'disabled'}]: {t.target_url} (selector={t.selector or '-'})")
    return 0


def _cmd_sync_schedules(args: argparse.Namespace) -> int:
    res = sync_schedules(
        apply=bool(args.apply),
        service_url=args.service_url,
        project=args.project,
        location=args.location,
    )
    _print_json(res)
    return 0


def _cmd_run_bot(args: argparse.Namespace) -> int:
    validate_safe_name(args.bot_name, kind="bot")
    repo_override = _validate_repo(args.repo) if args.repo else None
    cfg = get_settings()
    demo = bool(args.demo or cfg.default_demo)
    receipt = asyncio.run(
        run_declarative_bot(
            args.bot_name,
            args.prompt,
            demo=demo,
            repo_override=repo_override,
            url_override=args.url,
        )
    )
    return _print_receipt(receipt, as_json=args.as_json)


def _cmd_cost_report(args: argparse.Namespace) -> int:
    if args.baseline_monthly_usd is not None and args.baseline_monthly_usd < 0:
        raise ValueError("--baseline-monthly-usd must be non-negative")
    if args.runs_per_month <= 0:
        raise ValueError("--runs-per-month must be a positive integer")

    cfg = get_settings()
    receipts = load_run_receipts(cfg.runs_log_path)
    data = summarize_receipts(
        receipts,
        baseline_monthly_usd=args.baseline_monthly_usd,
        projected_runs_per_month=args.runs_per_month,
    )
    if args.as_json:
        _print_json(data)
        return 0

    total_tokens = data["total_input_tokens"] + data["total_output_tokens"]
    print("AgentOps Cost Report")
    print(
        f"  Runs               : {data['total_runs']} total "
        f"(completed={data['completed_runs']}, "
        f"awaiting_approval={data['awaiting_approval_runs']}, "
        f"failed={data['failed_runs']}; "
        f"demo={data['demo_runs']}, live={data['live_runs']})"
    )
    print(
        f"  Tokens             : {total_tokens:,} total "
        f"(in={data['total_input_tokens']:,}, "
        f"out={data['total_output_tokens']:,}, "
        f"cached={data['total_cached_input_tokens']:,})"
    )
    print(
        f"  Recorded Cost (USD): ${data['total_cost_usd']:.6f} "
        f"(SP 10% off: ${data['total_cost_with_sp_usd']:.6f})"
    )
    print(
        f"  Avg / Run (USD)    : ${data['avg_cost_per_run_usd']:.6f} "
        f"(SP 10% off: ${data['avg_cost_with_sp_per_run_usd']:.6f})"
    )
    print(
        f"  Projected ({data['projected_runs_per_month']:,}/mo): "
        f"${data['projected_monthly_cost_usd']:.4f} "
        f"(SP 10% off: ${data['projected_monthly_cost_with_sp_usd']:.4f})"
    )
    if data["baseline_monthly_usd"] is not None:
        print(f"  Baseline / mo (USD): ${data['baseline_monthly_usd']:,.2f}")
        if data["estimated_monthly_savings_usd"] is not None:
            print(
                f"  Est. Savings / mo  : ${data['estimated_monthly_savings_usd']:,.2f} "
                f"({data['estimated_savings_pct']:.2f}%)"
            )
        else:
            print("  Est. Savings / mo  : n/a (no recorded runs yet)")
    if data["demo_runs"] > 0:
        print(
            "  Note               : Includes synthetic [DEMO] token fixtures — "
            "measure real savings on live traffic."
        )

    if data["by_workflow"]:
        print("  By Workflow:")
        for wf_name, stats in sorted(data["by_workflow"].items()):
            print(
                f"    - {wf_name}: runs={stats['runs']}, "
                f"cost=${stats['total_cost_usd']:.6f} "
                f"(SP: ${stats['total_cost_with_sp_usd']:.6f})"
            )

    if data["by_tier"]:
        print("  By Model Tier:")
        for tier_name, stats in sorted(data["by_tier"].items()):
            print(
                f"    - {tier_name}: steps={stats['steps']}, "
                f"in={stats['input_tokens']:,}, out={stats['output_tokens']:,}, "
                f"cached={stats['cached_input_tokens']:,}, "
                f"cost=${stats['total_cost_usd']:.6f}"
            )
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from agentops.server import create_app

    cfg = get_settings()
    if cfg.api_token is None and args.host in {"127.0.0.1", "localhost"}:
        ephemeral = secrets.token_urlsafe(24)
        os.environ["AGENTOPS_API_TOKEN"] = ephemeral
        cfg = get_settings()
        print(
            "WARNING: AGENTOPS_API_TOKEN is unset; generated a one-time token for "
            "this local loopback server only:",
            file=sys.stderr,
        )
        print(f"  {ephemeral}", file=sys.stderr)

    print(f"AgentOps Control Plane listening on http://{args.host}:{args.port}")
    app = create_app(cfg, mount_adk=not bool(args.no_adk), web=bool(args.web))
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI argument parser."""
    json_parent = argparse.ArgumentParser(add_help=False)
    json_parent.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON output.",
    )

    parser = argparse.ArgumentParser(
        prog="agentops",
        description="AgentOps CLI for ADK 2.0 internal automations.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        default=False,
        help="Emit machine-readable JSON output.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    p_status = subparsers.add_parser(
        "status",
        parents=[json_parent],
        help="Check GitHub and Gemini integration connectivity.",
    )
    p_status.set_defaults(handler=_cmd_status)

    p_create_bot = subparsers.add_parser(
        "create-bot",
        parents=[json_parent],
        help="Generate a declarative bot YAML from a plain-language prompt.",
    )
    p_create_bot.add_argument(
        "--from-prompt", required=True, help="Description of what the bot should do."
    )
    p_create_bot.add_argument(
        "--repo", default=None, help="Optional target GitHub repo (owner/repo)."
    )
    p_create_bot.add_argument(
        "--env", default="dev-python", help="Target environment profile."
    )
    p_create_bot.add_argument(
        "--tier", default="fast", help="Model tier (fast, coder, architect)."
    )
    p_create_bot.add_argument(
        "--save", action="store_true", help="Save generated bot to bots/<name>.yaml."
    )
    p_create_bot.add_argument(
        "--demo", action="store_true", help="Generate in offline demo mode."
    )
    p_create_bot.set_defaults(handler=_cmd_create_bot)

    p_approve = subparsers.add_parser(
        "approve",
        parents=[json_parent],
        help="Approve (or reject) a run awaiting HITL approval.",
    )
    p_approve.add_argument("run_id", help="ID of the run awaiting approval.")
    p_approve.add_argument(
        "--reject",
        action="store_true",
        help="Reject the pending action instead of executing it.",
    )
    p_approve.set_defaults(handler=_cmd_approve)

    p_envs = subparsers.add_parser(
        "list-envs", parents=[json_parent], help="List environment snapshots."
    )
    p_envs.set_defaults(handler=_cmd_list_envs)

    p_bots = subparsers.add_parser(
        "list-bots", parents=[json_parent], help="List declarative bots."
    )
    p_bots.set_defaults(handler=_cmd_list_bots)

    p_fleet_list = subparsers.add_parser(
        "list-fleet", parents=[json_parent], help="List configured scraper fleet targets."
    )
    p_fleet_list.set_defaults(handler=_cmd_list_fleet)

    p_sched = subparsers.add_parser(
        "sync-schedules", parents=[json_parent], help="Preview or apply Cloud Scheduler jobs."
    )
    p_sched.add_argument("--apply", action="store_true", help="Create/update jobs via Cloud Scheduler API.")
    p_sched.add_argument("--service-url", default=None)
    p_sched.add_argument("--project", default=None)
    p_sched.add_argument("--location", default=None)
    p_sched.set_defaults(handler=_cmd_sync_schedules)

    p_models = subparsers.add_parser(
        "list-models", parents=[json_parent], help="List configured Gemini 4 tiers."
    )
    p_models.set_defaults(handler=_cmd_list_models)

    p_build = subparsers.add_parser(
        "build-env",
        parents=[json_parent],
        help="Render a Cloud Run snapshot Dockerfile and deploy command.",
    )
    p_build.add_argument("env_name", help="Environment profile name.")
    p_build.add_argument(
        "--write", default=None, help="Write rendered Dockerfile within cwd."
    )
    p_build.add_argument(
        "--project", default="YOUR_PROJECT", help="GCP project ID for deploy command."
    )
    p_build.add_argument(
        "--region", default="us-central1", help="Cloud Run region for deploy command."
    )
    p_build.set_defaults(handler=_cmd_build_env)

    p_run = subparsers.add_parser(
        "run", parents=[json_parent], help="Execute a workflow or declarative bot."
    )
    run_sub = p_run.add_subparsers(dest="run_target", required=True)

    p_arch = run_sub.add_parser(
        "architect", parents=[json_parent], help="Run the architect workflow."
    )
    p_arch.add_argument("--component", required=True, help="Target component name.")
    p_arch.add_argument("--requirements", required=True, help="Design requirements.")
    p_arch.add_argument("--env", default="dev-python", help="Environment profile.")
    p_arch.add_argument(
        "--repo", default=None, help="Optional GitHub repo slug (owner/name)."
    )
    p_arch.add_argument(
        "--branch", default="main", help="Base branch for repo inspection and ADR PR."
    )
    p_arch.add_argument(
        "--open-pr",
        action="store_true",
        help="Open a GitHub pull request with the generated ADR.",
    )
    p_arch.add_argument(
        "--approve",
        action="store_true",
        help="Approve HITL-gated PR creation immediately.",
    )
    p_arch.add_argument("--demo", action="store_true", help="Run in offline demo mode.")
    p_arch.add_argument(
        "--write-adr", action="store_true", help="Write ADR markdown artifact."
    )
    p_arch.add_argument("--refine-passes", type=int, default=1, help="Self-critique passes (1-2).")
    p_arch.add_argument("--model", default=None, help="Approved alternative model ID within the tier.")
    p_arch.set_defaults(handler=_cmd_run_architect)

    p_pr = run_sub.add_parser(
        "pr-review", parents=[json_parent], help="Run the PR review loop workflow."
    )
    p_pr.add_argument(
        "--repo",
        default=None,
        help="GitHub repo slug (defaults to AGENTOPS_DEFAULT_REPO or client/demo-repo).",
    )
    p_pr.add_argument("--pr", type=int, default=42, help="Pull request number.")
    p_pr.add_argument("--env", default="dev-python", help="Environment profile.")
    p_pr.add_argument(
        "--max-iterations", type=int, default=3, help="Maximum review cycles (1-5)."
    )
    p_pr.add_argument(
        "--diff-file", default=None, help="Optional diff file within cwd (max 256 KB)."
    )
    p_pr.add_argument(
        "--no-post-review",
        action="store_true",
        help="Do not post review verdicts to GitHub.",
    )
    p_pr.add_argument(
        "--no-push-fixes",
        action="store_true",
        help="Do not push automated fix commits to the PR branch.",
    )
    p_pr.add_argument("--demo", action="store_true", help="Run in offline demo mode.")
    p_pr.add_argument("--reviewer-tier", default=None, help="Override reviewer tier (e.g. security).")
    p_pr.add_argument("--model", default=None, help="Approved alternative model ID within the tier.")
    p_pr.add_argument("--max-cost-usd", type=float, default=None, help="Optional USD cost cap for the loop.")
    p_pr.set_defaults(handler=_cmd_run_pr_review)

    p_scrape = run_sub.add_parser(
        "scraping-fleet",
        parents=[json_parent],
        help="Run the scraping fleet remediation workflow.",
    )
    p_scrape.add_argument(
        "--scraper", default="pricing-scraper", help="Target scraper name."
    )
    p_scrape.add_argument("--env", default="dev-scraper", help="Environment profile.")
    p_scrape.add_argument(
        "--repo", default=None, help="Optional GitHub repo slug (owner/name)."
    )
    p_scrape.add_argument(
        "--url", default=None, help="Target URL for live scraper health checks."
    )
    p_scrape.add_argument(
        "--selector", default=None, help="CSS selector expected on the target URL."
    )
    p_scrape.add_argument(
        "--target-file",
        default="scrapers/catalog_scraper.py",
        help="Scraper source file path within the target repository.",
    )
    p_scrape.add_argument(
        "--branch", default="main", help="Base branch for the remediation PR."
    )
    p_scrape.add_argument(
        "--approve",
        action="store_true",
        help="Approve HITL-gated open_pr/deploy_dev actions.",
    )
    p_scrape.add_argument(
        "--healthy",
        action="store_true",
        help="Simulate a healthy scraper check in demo mode.",
    )
    p_scrape.add_argument(
        "--demo", action="store_true", help="Run in offline demo mode."
    )
    p_scrape.add_argument("--open-issue", action="store_true", help="Open a GitHub bug issue on failure.")
    p_scrape.add_argument("--deploy-workflow", default=None, help="Optional GitHub Actions workflow filename to dispatch on dev.")
    p_scrape.add_argument("--dev-verify-url", default=None, help="Optional dev URL to verify selector after fix.")
    p_scrape.set_defaults(handler=_cmd_run_scraping_fleet)

    p_fleet = run_sub.add_parser("fleet", parents=[json_parent], help="Run all enabled scraper fleet targets.")
    p_fleet.add_argument("--targets", default=None, help="Comma-separated target names to run.")
    p_fleet.add_argument("--approve", action="store_true", help="Approve HITL-gated actions.")
    p_fleet.add_argument("--demo", action="store_true", help="Run in offline demo mode.")
    p_fleet.set_defaults(handler=_cmd_run_fleet)

    p_ci = run_sub.add_parser("ci-triage", parents=[json_parent], help="Diagnose failing CI/CD runs.")
    p_ci.add_argument("--repo", default=None)
    p_ci.add_argument("--branch", default="main")
    p_ci.add_argument("--env", default="dev-ci")
    p_ci.add_argument("--run-id", type=int, default=None)
    p_ci.add_argument("--log-excerpt", default=None)
    p_ci.add_argument("--open-issue", action="store_true")
    p_ci.add_argument("--open-pr", action="store_true")
    p_ci.add_argument("--approve", action="store_true")
    p_ci.add_argument("--demo", action="store_true")
    p_ci.set_defaults(handler=_cmd_run_ci_triage)

    p_bot = run_sub.add_parser(
        "bot", parents=[json_parent], help="Run a declarative YAML bot."
    )
    p_bot.add_argument("bot_name", help="Bot configuration name.")
    p_bot.add_argument("--prompt", required=True, help="Prompt passed to the bot.")
    p_bot.add_argument(
        "--repo", default=None, help="Optional GitHub repo override (owner/name)."
    )
    p_bot.add_argument(
        "--url", default=None, help="Optional target URL override for fetch_url bots."
    )
    p_bot.add_argument("--demo", action="store_true", help="Run in offline demo mode.")
    p_bot.set_defaults(handler=_cmd_run_bot)

    p_cost = subparsers.add_parser(
        "cost-report",
        parents=[json_parent],
        help="Summarize recorded run costs and savings.",
    )
    p_cost.add_argument(
        "--baseline-monthly-usd",
        type=float,
        default=None,
        help="Optional current monthly baseline spend in USD.",
    )
    p_cost.add_argument(
        "--runs-per-month",
        type=int,
        default=1000,
        help="Projected monthly run volume.",
    )
    p_cost.set_defaults(handler=_cmd_cost_report)

    p_serve = subparsers.add_parser(
        "serve",
        parents=[json_parent],
        help="Start the AgentOps FastAPI control plane.",
    )
    p_serve.add_argument(
        "--host", default="127.0.0.1", help="Bind host (defaults to loopback)."
    )
    p_serve.add_argument("--port", type=int, default=8000, help="Bind port.")
    p_serve.add_argument(
        "--web", action="store_true", help="Enable the bundled ADK web UI under /adk."
    )
    p_serve.add_argument(
        "--no-adk", action="store_true", help="Disable mounting the ADK FastAPI app."
    )
    p_serve.set_defaults(handler=_cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning process exit code."""
    load_dotenv_if_enabled()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1

    try:
        return int(args.handler(args))
    except Exception as exc:
        msg = redact_sensitive(str(exc)) or type(exc).__name__
        if getattr(args, "as_json", False):
            _print_json({"error": msg})
        else:
            print(f"Error: {msg}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
