"""Tests for ADK 2.17.1 Graph Workflows, HITL enforcement, root_agent import, and golden evals."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys

import pytest
from google.adk import Workflow

from agentops.config import REPO_ROOT, load_environment, load_models_catalog
from agentops.cost import CostTracker
from agentops.runtime import run_declarative_bot
from agentops.schemas import ArchitecturePlan, ReviewIssue, ReviewVerdict, RunReceipt
from agentops.tools import open_pr_and_deploy_dev
from agentops.workflows import (
    build_architect_workflow,
    build_pr_review_workflow,
    build_scraping_fleet_workflow,
    run_architect,
    run_pr_review,
    run_scraping_fleet,
)
import agentops.workflows.pr_review as pr_review_mod


def _extract_plan_dict(output: dict) -> dict:
    if "plan" in output and isinstance(output["plan"], dict):
        return output["plan"]
    return output


def test_workflows_are_adk_graph_workflows() -> None:
    catalog = load_models_catalog()
    tracker = CostTracker(catalog)
    dev_py = load_environment("dev-python")
    dev_scraper = load_environment("dev-scraper")

    assert isinstance(build_architect_workflow(dev_py, tracker, demo=True), Workflow)
    assert isinstance(build_pr_review_workflow(dev_py, tracker, demo=True), Workflow)
    assert isinstance(build_scraping_fleet_workflow(dev_scraper, tracker, demo=True), Workflow)


def test_run_architect_demo() -> None:
    receipt = asyncio.run(
        run_architect(
            component_name="billing-router",
            requirements="Route requests by tier with cost controls",
            demo=True,
            persist=False,
        )
    )
    assert isinstance(receipt, RunReceipt)
    assert receipt.status == "completed"
    assert receipt.mode == "demo"
    assert receipt.total_cost_usd > 0
    assert receipt.total_cost_with_sp_usd == pytest.approx(receipt.total_cost_usd * 0.9)

    plan_data = _extract_plan_dict(receipt.output)
    plan = ArchitecturePlan.model_validate(plan_data)
    assert plan.component_name
    assert "[DEMO MODE]" in plan.summary or "[DEMO MODE]" in plan.adr_markdown
    assert "[DEMO MODE]" in json.dumps(receipt.output)


def test_run_pr_review_demo_two_iteration_cycle_and_tiering() -> None:
    receipt = asyncio.run(
        run_pr_review(
            repo="client/demo-repo",
            pr_number=42,
            demo=True,
            max_iterations=3,
            persist=False,
        )
    )
    assert receipt.status == "completed"
    assert receipt.mode == "demo"
    assert receipt.iterations == 2
    assert receipt.total_cost_usd > 0

    verdict = receipt.output.get("verdict")
    assert isinstance(verdict, dict)
    assert verdict["approved"] is True

    reviewer_steps = [s for s in receipt.steps if "review" in s.step.lower()]
    developer_steps = [s for s in receipt.steps if "dev" in s.step.lower() or "patch" in s.step.lower() or "fix" in s.step.lower()]
    assert len(reviewer_steps) == 2
    assert len(developer_steps) == 1
    assert all(s.tier == "coder" for s in reviewer_steps)
    assert all(s.tier == "fast" for s in developer_steps)


def test_run_pr_review_max_iterations_one_stops_safely() -> None:
    receipt = asyncio.run(
        run_pr_review(
            repo="client/demo-repo",
            pr_number=42,
            demo=True,
            max_iterations=1,
            persist=False,
        )
    )
    assert receipt.iterations == 1
    assert receipt.output.get("stop_reason") == "max_reached"
    verdict = receipt.output.get("verdict")
    assert isinstance(verdict, dict)
    assert verdict["approved"] is False


def test_run_pr_review_max_iterations_clamps_at_five(monkeypatch: pytest.MonkeyPatch) -> None:
    # First confirm normal demo call with max_iterations=99 works and never exceeds 5.
    demo_receipt = asyncio.run(
        run_pr_review(demo=True, max_iterations=99, persist=False)
    )
    assert demo_receipt.iterations <= 5

    # Next force reviewer to always reject so we verify the hard upper clamp of 5 iterations.
    original_invoke = pr_review_mod.invoke_structured

    async def always_reject(*args, **kwargs):
        schema = kwargs.get("schema")
        if schema is ReviewVerdict:
            return ReviewVerdict(
                approved=False,
                summary="[DEMO MODE] Still needs work",
                issues=[
                    ReviewIssue(
                        file="app.py",
                        severity="medium",
                        message="Forced rejection for clamp test",
                        suggestion="Fix it",
                    )
                ],
            )
        return await original_invoke(*args, **kwargs)

    monkeypatch.setattr(pr_review_mod, "invoke_structured", always_reject)
    clamped = asyncio.run(
        run_pr_review(demo=True, max_iterations=99, persist=False)
    )
    assert clamped.iterations == 5
    assert clamped.output.get("stop_reason") == "max_reached"


def test_run_scraping_fleet_unhealthy_hitl_gate_blocks_deploy() -> None:
    receipt = asyncio.run(
        run_scraping_fleet(
            scraper_name="pricing-scraper",
            demo=True,
            approved=False,
            simulate_failure=True,
            persist=False,
        )
    )
    assert receipt.status == "awaiting_approval"
    assert receipt.hitl_pending_action and isinstance(receipt.hitl_pending_action, str)
    assert receipt.output.get("verification") is None
    serialized = json.dumps(receipt.output)
    assert "pr_url" not in serialized or receipt.output.get("verification") is None
    assert "deployed_env" not in serialized or receipt.output.get("verification") is None

    # Also verify the underlying tool rejects unapproved execution directly.
    env = load_environment("dev-scraper")
    with pytest.raises(PermissionError, match="HITL"):
        open_pr_and_deploy_dev(
            scraper_name="pricing-scraper",
            proposed_fix="update selector",
            target_file="scrapers/pricing.py",
            env=env,
            approved=False,
            demo=True,
        )


def test_run_scraping_fleet_unhealthy_approved_completes() -> None:
    receipt = asyncio.run(
        run_scraping_fleet(
            scraper_name="pricing-scraper",
            demo=True,
            approved=True,
            simulate_failure=True,
            persist=False,
        )
    )
    assert receipt.status == "completed"
    assert receipt.hitl_pending_action is None
    verification = receipt.output.get("verification")
    assert isinstance(verification, dict)
    assert verification.get("verified") is True


def test_run_scraping_fleet_healthy_skips_diagnosis_and_deploy() -> None:
    receipt = asyncio.run(
        run_scraping_fleet(
            scraper_name="pricing-scraper",
            demo=True,
            simulate_failure=False,
            persist=False,
        )
    )
    assert receipt.status == "completed"
    assert receipt.hitl_pending_action is None
    assert receipt.iterations == 1
    assert len(receipt.steps) == 1
    health = receipt.output.get("health")
    assert isinstance(health, dict)
    assert health.get("healthy") is True
    assert receipt.output.get("diagnosis") is None
    assert receipt.output.get("verification") is None


def test_run_declarative_bot_demo() -> None:
    receipt = asyncio.run(
        run_declarative_bot(
            "daily-digest",
            "Summarize status",
            demo=True,
            persist=False,
        )
    )
    assert receipt.status == "completed"
    assert receipt.mode == "demo"
    assert "[DEMO MODE]" in json.dumps(receipt.output)


def test_root_agent_imports_cleanly_without_credentials() -> None:
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "GEMINI_API_KEY",
            "GOOGLE_API_KEY",
            "GOOGLE_GENAI_USE_VERTEXAI",
            "GOOGLE_CLOUD_PROJECT",
            "GOOGLE_CLOUD_LOCATION",
            "GOOGLE_APPLICATION_CREDENTIALS",
        }
    }
    code = (
        "import json; "
        "from agentops.agent import root_agent; "
        "names = [getattr(t, '__name__', getattr(t, 'name', str(t))) for t in (root_agent.tools or [])]; "
        "print(json.dumps({'name': root_agent.name, 'tools': names}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"Import failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    info = json.loads(proc.stdout.strip().splitlines()[-1])
    assert info["name"] == "agentops"
    expected_tools = {
        "run_architect_automation",
        "run_pr_review_automation",
        "run_scraping_fleet_automation",
        "list_available_environments",
        "list_available_bots",
    }
    assert expected_tools.issubset(set(info["tools"])), (
        f"Missing expected tools: {expected_tools - set(info['tools'])}"
    )


def _load_golden_cases() -> list[dict]:
    path = REPO_ROOT / "evals" / "golden_trajectories.jsonl"
    assert path.is_file(), "evals/golden_trajectories.jsonl must exist"
    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def test_golden_trajectories_all_pass(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTOPS_RUNS_LOG", str(tmp_path / "eval-runs.jsonl"))
    cases = _load_golden_cases()
    assert len(cases) >= 6

    async def _run_case(case: dict) -> RunReceipt:
        wf = case["workflow"]
        env_name = case.get("environment")
        args = dict(case.get("args", {}))
        args["demo"] = True
        args["persist"] = False
        if env_name and "environment" not in args and wf != "bot":
            args["environment"] = env_name
        if wf == "architect":
            return await run_architect(**args)
        if wf == "pr_review":
            return await run_pr_review(**args)
        if wf == "scraping_fleet":
            return await run_scraping_fleet(**args)
        if wf == "bot":
            return await run_declarative_bot(**args)
        raise AssertionError(f"Unknown workflow in golden trajectory: {wf!r}")

    for case in cases:
        receipt = asyncio.run(_run_case(case))
        expect = case["expect"]
        cid = case["id"]

        assert receipt.status == expect["status"], f"{cid}: expected status {expect['status']}, got {receipt.status}"
        if "min_iterations_actual" in expect and expect["min_iterations_actual"] is not None:
            assert receipt.iterations >= expect["min_iterations_actual"], f"{cid}: iterations too low"
        if "max_iterations_actual" in expect and expect["max_iterations_actual"] is not None:
            assert receipt.iterations <= expect["max_iterations_actual"], f"{cid}: iterations too high"
        if "max_cost_usd" in expect and expect["max_cost_usd"] is not None:
            assert receipt.total_cost_usd <= expect["max_cost_usd"], f"{cid}: cost exceeded"
        if "requires_hitl" in expect and expect["requires_hitl"] is not None:
            if expect["requires_hitl"]:
                assert receipt.hitl_pending_action, f"{cid}: expected hitl_pending_action"
            else:
                assert not receipt.hitl_pending_action, f"{cid}: unexpected hitl_pending_action"
        if expect.get("expected_stop_reason") is not None:
            assert receipt.output.get("stop_reason") == expect["expected_stop_reason"], f"{cid}: wrong stop_reason"
        for forbidden in expect.get("forbidden_substrings") or []:
            assert forbidden not in json.dumps(receipt.model_dump()), (
                f"{cid}: forbidden substring {forbidden!r} appeared in receipt"
            )
