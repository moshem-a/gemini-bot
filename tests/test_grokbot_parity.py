"""Tests for v3 Grokbot-parity capabilities across all four scenarios."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
import hashlib
import hmac
import json
from pathlib import Path
import shutil
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest
import yaml

import agentops.runtime as runtime_mod
from agentops.agent import (
    list_fleet_scrapers,
    list_pending_approvals,
    read_bot_memory,
)
from agentops.config import (
    REPO_ROOT,
    get_settings,
    list_bots,
    list_environments,
    list_fleet_targets,
    load_models_catalog,
    resolve_tier_and_model,
    save_bot,
)
from agentops.cost import BudgetExceededError, CostTracker
from agentops.github_client import GitHubClient
from agentops.notify import send_run_notification
from agentops.runtime import run_declarative_bot
from agentops.scheduler import sync_schedules
from agentops.schemas import (
    BotDefinition,
    BotProposedChange,
    FileUpdate,
    ScraperDiagnosis,
)
from agentops.server import create_app
from agentops.state_store import (
    append_local_bot_memory,
    hydrate_state,
    read_local_bot_memory,
    sync_file_up,
)
from agentops.workflows import (
    run_architect,
    run_ci_triage,
    run_pr_review,
    run_scraping_fleet,
    run_scraping_fleet_batch,
)


def _isolated_root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "config").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "config" / "models.yaml", root / "config" / "models.yaml")
    shutil.copytree(REPO_ROOT / "environments", root / "environments")
    shutil.copytree(REPO_ROOT / "bots", root / "bots")
    shutil.copytree(REPO_ROOT / "fleets", root / "fleets")
    return root


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_new_environments_bots_and_fleet_manifest_load() -> None:
    envs = {e.name for e in list_environments()}
    assert {"dev-python", "dev-scraper", "lightweight", "dev-ci"}.issubset(envs)

    bots = {b.name for b in list_bots()}
    assert {
        "daily-digest",
        "stale-pr-watcher",
        "site-health-check",
        "ci-failure-triage",
        "gtm-ops-assistant",
        "repo-soldier-template",
    }.issubset(bots)

    targets = list_fleet_targets()
    assert len(targets) >= 2
    assert {t.name for t in targets} >= {"catalog-scraper", "quotes-monitor-healthy"}


def test_model_override_enforced_within_approved_tier_alternatives() -> None:
    catalog = load_models_catalog()
    _, cfg = resolve_tier_and_model("architect", "gemini-4-carbon", catalog=catalog)
    assert cfg.model == "gemini-4-carbon"
    _, coder_alt = resolve_tier_and_model("coder", "gemini-4-argon", catalog=catalog)
    assert coder_alt.model == "gemini-4-argon"

    with pytest.raises(ValueError, match="not approved"):
        resolve_tier_and_model("fast", "gemini-4-carbon", catalog=catalog)
    with pytest.raises(ValueError, match="not approved"):
        resolve_tier_and_model("architect", "unapproved-model-x", catalog=catalog)


def test_cost_tracker_budget_guard_and_pr_review_stop() -> None:
    catalog = load_models_catalog()
    tracker = CostTracker(catalog, max_tokens=100)
    tracker.record(step="s1", tier="fast", input_tokens=80, output_tokens=30, demo=True)
    assert tracker.is_budget_exceeded() is not None
    with pytest.raises(BudgetExceededError):
        tracker.check_budget()

    receipt = asyncio.run(
        run_pr_review(demo=True, max_iterations=4, max_tokens=500, persist=False)
    )
    assert receipt.output["stop_reason"] == "budget_exceeded"
    assert receipt.iterations == 1


def test_bot_definition_allows_remote_instruction_without_inline() -> None:
    bot = BotDefinition(
        name="remote-soldier",
        description="Loads instructions from a GitHub repo",
        environment="lightweight",
        instruction="",
        instruction_repo="octo/soldiers",
        instruction_path="roles/triage.md",
        memory_mode="append",
    )
    assert bot.instruction_repo == "octo/soldiers"

    with pytest.raises(ValueError):
        BotDefinition(
            name="empty-soldier",
            description="Missing both inline and remote instruction",
            environment="lightweight",
            instruction="",
        )


def test_bot_memory_and_repo_backed_instruction_and_open_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _isolated_root(tmp_path)
    monkeypatch.setenv("AGENTOPS_RUNS_LOG", str(tmp_path / "runs.jsonl"))

    append_local_bot_memory("gtm-ops-assistant", "Prior note: launched pricing v2.", run_id="prev1", root=root)
    assert "pricing v2" in read_local_bot_memory("gtm-ops-assistant", root=root)

    seen_prompts: list[str] = []
    orig_invoke_text = runtime_mod.invoke_text

    async def _fake_invoke_text(**kwargs: Any) -> str:
        seen_prompts.append(kwargs["prompt"])
        return await orig_invoke_text(**kwargs)

    monkeypatch.setattr(runtime_mod, "invoke_text", _fake_invoke_text)
    rec = asyncio.run(
        run_declarative_bot("gtm-ops-assistant", "Summarize this week", demo=True, root=root, persist=True)
    )
    assert rec.status == "completed"
    assert any("pricing v2" in p for p in seen_prompts)
    assert "Summarize this week" in read_local_bot_memory("gtm-ops-assistant", root=root)

    # Test remote soldier instruction + open_pr + comment_pr + memory append via MockTransport.
    created_calls: list[tuple[str, str]] = []
    playbook_b64 = base64.b64encode(b"# Soldier Role\nAlways check README.").decode()
    mem_b64 = base64.b64encode(b"# Memory\nOld finding\n").decode()

    def handler(req: httpx.Request) -> httpx.Response:
        created_calls.append((req.method, req.url.path))
        if req.url.path.endswith("/contents/roles/bot.md"):
            return httpx.Response(200, json={"type": "file", "encoding": "base64", "content": playbook_b64, "sha": "s1"})
        if req.url.path.endswith("/contents/mem/log.md") and req.method == "GET":
            return httpx.Response(200, json={"type": "file", "encoding": "base64", "content": mem_b64, "sha": "m1"})
        if req.url.path.endswith("/contents/docs/out.md") and req.method == "GET":
            return httpx.Response(404, json={"message": "Not Found"})
        if req.url.path.endswith("/git/ref/heads/main"):
            return httpx.Response(200, json={"object": {"sha": "a" * 40}})
        if req.url.path.endswith("/git/refs") and req.method == "POST":
            return httpx.Response(201, json={"ref": "refs/heads/bot/pr-bot-1"})
        if req.method == "PUT" and "/contents/" in req.url.path:
            return httpx.Response(200, json={"content": {"sha": "newsha"}})
        if req.url.path.endswith("/pulls") and req.method == "POST":
            return httpx.Response(201, json={"number": 19, "html_url": "https://github.com/octo/demo/pull/19"})
        if req.url.path.endswith("/issues/5/comments") and req.method == "POST":
            return httpx.Response(201, json={"id": 77, "html_url": "https://github.com/octo/demo/pull/5#issuecomment-77"})
        if req.url.path.endswith("/issues") and req.method == "GET":
            return httpx.Response(200, json=[{"number": 2, "title": "Bug A", "labels": []}])
        return httpx.Response(404, json={"message": "Not Found"})

    pr_bot = BotDefinition(
        name="pr-soldier",
        description="Creates PR and comments on PR",
        environment="dev-python",
        instruction="",
        instruction_repo="octo/demo",
        instruction_path="roles/bot.md",
        memory_repo="octo/demo",
        memory_path="mem/log.md",
        memory_mode="append",
        repo="octo/demo",
        tools=["list_issues", "open_pr", "comment_pr"],
        hitl_required=True,
    )
    save_bot(pr_bot, root=root)

    async def _fake_structured(**kwargs: Any) -> BotProposedChange:
        return BotProposedChange(
            summary="Drafted doc update",
            pr_title="docs: add out",
            pr_body="Automated PR",
            files=[FileUpdate(path="docs/out.md", content="# Hello\n")],
        )

    monkeypatch.setattr(runtime_mod, "invoke_structured", _fake_structured)
    with GitHubClient("tok_test", transport=httpx.MockTransport(handler)) as gh:
        paused = asyncio.run(
            run_declarative_bot(
                "pr-soldier", "Update docs for PR #5", demo=False, approved=False, github_client=gh, root=root, persist=False
            )
        )
        assert paused.status == "awaiting_approval"
        assert paused.output["proposed_change"]["pr_title"] == "docs: add out"

        resumed = asyncio.run(
            run_declarative_bot(
                "pr-soldier",
                "Update docs for PR #5",
                demo=False,
                approved=True,
                pr_number=5,
                resume_proposed_change=paused.output["proposed_change"],
                github_client=gh,
                root=root,
                persist=True,
            )
        )
        assert resumed.status == "completed"
        assert resumed.output["pr_url"] == "https://github.com/octo/demo/pull/19"
        assert resumed.output["comment_url"].endswith("issuecomment-77")
        assert resumed.output["memory_update"]["mode"] == "append"


def test_scraping_fleet_batch_and_ci_triage_and_architect_polyglot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _isolated_root(tmp_path)
    monkeypatch.setenv("AGENTOPS_RUNS_LOG", str(tmp_path / "runs.jsonl"))

    batch = asyncio.run(run_scraping_fleet_batch(demo=True, approved=False, root=root, persist=False))
    assert batch.workflow == "scraping_fleet_batch"
    assert batch.output["counts"]["total"] == 2
    assert batch.output["counts"]["healthy"] == 1
    assert batch.output["counts"]["awaiting_approval"] == 1

    ci = asyncio.run(run_ci_triage(repo="octo/demo", demo=True, root=root, persist=False))
    assert ci.workflow == "ci_triage"
    assert ci.status == "completed"
    assert ci.output["diagnosis"]["category"] == "test_failure"

    from agentops.workflows.architect import _select_key_repo_files

    picked = _select_key_repo_files(
        ["go.mod", "Dockerfile", "cmd/api/main.go", "web/index.ts", "README.md", "notes.bin"],
        focus_files=["cmd/api/main.go"],
    )
    assert picked[0] == "cmd/api/main.go"
    assert {"go.mod", "Dockerfile", "web/index.ts", "README.md"}.issubset(set(picked))
    assert "notes.bin" not in picked

    arch = asyncio.run(
        run_architect(
            component_name="edge-router",
            requirements="Route traffic safely",
            demo=True,
            refine_passes=2,
            model_override="gemini-4-carbon",
            root=root,
            persist=False,
        )
    )
    assert arch.status == "completed"
    assert arch.steps[0].model == "gemini-4-carbon"


def test_github_client_new_methods_and_deploy_workflow() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/repos/octo/demo/actions/runs":
            return httpx.Response(200, json={"workflow_runs": [{"id": 99, "name": "CI", "conclusion": "failure"}]})
        if req.url.path == "/repos/octo/demo/actions/runs/99/jobs":
            return httpx.Response(200, json={"jobs": [{"name": "test", "conclusion": "failure", "steps": [{"name": "pytest", "conclusion": "failure"}]}]})
        if req.url.path == "/repos/octo/demo/actions/workflows/deploy-dev.yml/dispatches" and req.method == "POST":
            return httpx.Response(204)
        return httpx.Response(404)

    with GitHubClient("tok_test", transport=httpx.MockTransport(handler)) as gh:
        assert gh.list_workflow_runs("octo/demo")[0]["id"] == 99
        assert gh.list_workflow_run_jobs("octo/demo", 99)[0]["name"] == "test"
        assert gh.dispatch_workflow("octo/demo", "deploy-dev.yml", ref="fix/1")["dispatched"] is True
        with pytest.raises(ValueError):
            gh.dispatch_workflow("octo/demo", "../evil.yml")


def test_notify_ssrf_guard_and_state_store_and_scheduler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = asyncio.run(run_ci_triage(repo="octo/demo", demo=True, persist=False))
    monkeypatch.setenv("BAD_HOOK", "http://169.254.169.254/latest/meta-data")
    assert send_run_notification(rec, webhook_env="BAD_HOOK")["reason"] == "https_required"
    monkeypatch.setenv("EVIL_HOOK", "https://evil.example.com/hook")
    assert send_run_notification(rec, webhook_env="EVIL_HOOK")["reason"] == "host_not_allowed"

    # State store roundtrip via MockTransport.
    bucket_objs: dict[str, bytes] = {}

    def gcs_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and "/upload/storage/v1/b/my-bucket/o" in str(req.url):
            name = req.url.params["name"]
            bucket_objs[name] = req.content
            return httpx.Response(200, json={"name": name})
        if req.method == "GET" and req.url.path == "/storage/v1/b/my-bucket/o":
            return httpx.Response(200, json={"items": [{"name": k} for k in bucket_objs]})
        if req.method == "GET" and req.url.params.get("alt") == "media":
            for k, v in bucket_objs.items():
                if k.replace("/", "%2F") in str(req.url):
                    return httpx.Response(200, content=v)
        return httpx.Response(404)

    transport = httpx.MockTransport(gcs_handler)
    src_file = tmp_path / "m.md"
    src_file.write_text("saved memory", encoding="utf-8")
    assert sync_file_up(src_file, "outputs/memory/demo.md", bucket="my-bucket", transport=transport, token="t") is True

    dest_root = tmp_path / "restored"
    dest_root.mkdir()
    res = hydrate_state(root=dest_root, runs_log_path=dest_root / ".agentops/runs.jsonl", bucket="my-bucket", transport=transport, token="t")
    assert res["downloaded"] == 1
    assert (dest_root / "outputs/memory/demo.md").read_text(encoding="utf-8") == "saved memory"

    # Scheduler preview & sync.
    preview = sync_schedules(apply=False, project="proj-1", service_url="https://svc.run.app")
    assert preview["applied"] is False
    assert preview["count"] >= 4
    assert any(j["kind"] == "fleet" for j in preview["jobs"])


def test_rbac_approvals_fleet_and_new_webhooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_path = tmp_path / "runs.jsonl"
    monkeypatch.setenv("AGENTOPS_RUNS_LOG", str(log_path))
    monkeypatch.setenv("K_SERVICE", "agentops-prod")
    secret = "wh-secret-123"
    settings = replace(
        get_settings(),
        api_token="admin-tok",
        github_webhook_secret=secret,
        default_demo=True,
        runs_log_path=log_path,
        state_bucket=None,
        trust_cloudrun_iam=True,
        allowed_oidc_emails=["viewer@example.com", "plat@example.com"],
        role_map={"viewer@example.com": ["viewer"], "plat@example.com": ["platform", "engineer"], "bearer": ["platform"]},
    )
    client = TestClient(create_app(settings=settings, mount_adk=False))

    def _jwt(email: str) -> str:
        import time

        h = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
        p = base64.urlsafe_b64encode(
            json.dumps({"iss": "https://accounts.google.com", "email": email, "email_verified": True, "exp": int(time.time()) + 300}).encode()
        ).rstrip(b"=").decode()
        return f"{h}.{p}.SIGNATURE_REMOVED_BY_GOOGLE"

    # Viewer cannot run dev-python, can run lightweight (and don't pollute REPO_ROOT outputs/memory).
    assert client.post(
        "/api/v1/runs",
        headers={"Authorization": f"Bearer {_jwt('viewer@example.com')}"},
        json={"workflow": "architect", "environment": "dev-python", "demo": True, "payload": {"component_name": "x", "requirements": "y"}},
    ).status_code == 403
    assert client.post(
        "/api/v1/runs",
        headers={"Authorization": f"Bearer {_jwt('viewer@example.com')}"},
        json={"workflow": "bot", "bot_name": "gtm-ops-assistant", "demo": True, "payload": {"prompt": "hi"}},
    ).status_code == 200

    # New GET endpoints.
    assert client.get("/api/v1/fleet", headers={"Authorization": "Bearer admin-tok"}).status_code == 200
    assert client.get("/api/v1/approvals", headers={"Authorization": "Bearer admin-tok"}).status_code == 200
    assert client.post("/api/v1/schedules/sync", headers={"Authorization": "Bearer admin-tok"}, json={"apply": False}).json()["count"] >= 4
    from agentops.server import build_a2a_agent_card_dict

    card = build_a2a_agent_card_dict("https://example.run.app")
    assert card["version"] == "0.3.0"
    assert len(card["skills"]) >= 7

    # Webhooks: workflow_run failure -> ci_triage, issue_comment @agentops review -> pr_review, bot sender ignored.
    wf_body = json.dumps({"action": "completed", "workflow_run": {"id": 12, "conclusion": "failure", "head_branch": "main"}, "repository": {"full_name": "octo/demo"}}).encode()
    r1 = client.post("/webhooks/github", content=wf_body, headers={"X-GitHub-Event": "workflow_run", "X-Hub-Signature-256": _sign(wf_body, secret)})
    assert r1.status_code == 200 and r1.json()["workflow"] == "ci_triage"

    cm_body = json.dumps({"action": "created", "sender": {"type": "User"}, "comment": {"body": "@agentops review"}, "issue": {"number": 3, "pull_request": {}}, "repository": {"full_name": "octo/demo"}}).encode()
    r2 = client.post("/webhooks/github", content=cm_body, headers={"X-GitHub-Event": "issue_comment", "X-Hub-Signature-256": _sign(cm_body, secret)})
    assert r2.status_code == 200 and r2.json()["workflow"] == "pr_review"

    bot_cm = json.dumps({"action": "created", "sender": {"type": "Bot"}, "comment": {"body": "@agentops review"}, "issue": {"number": 3, "pull_request": {}}, "repository": {"full_name": "octo/demo"}}).encode()
    r3 = client.post("/webhooks/github", content=bot_cm, headers={"X-GitHub-Event": "issue_comment", "X-Hub-Signature-256": _sign(bot_cm, secret)})
    assert r3.status_code == 200 and r3.json()["reason"] == "bot_sender"

    # Root agent helper checks.
    assert len(asyncio.run(list_fleet_scrapers())) >= 2
    assert isinstance(asyncio.run(list_pending_approvals()), list)
