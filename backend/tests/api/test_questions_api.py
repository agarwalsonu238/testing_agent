"""A run that asks the developer "is this expected?" mid-test and carries on with the answer."""

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_claude
from app.ask_developer_mcp import ask_and_wait
from app.core.config import AskSettings, Settings
from app.integrations.claude_code import (
    AgentInvocation,
    ClaudeRunResult,
    PausedFn,
    ProgressFn,
    ToolCall,
)
from app.schemas.runs import RunParams
from app.services.run_manager import RunManager
from tests.api.test_staged_runs_api import _replies, _setup_repo, _until

FAILED_WAIT = ToolCall(
    id="t1",
    name="mcp__playwright__browser_wait_for",
    input={"text": "Published"},
    result_text="TimeoutError: Timeout 10000ms exceeded.",
    is_error=True,
)


class _AskingClaude:
    """The Functionality tester's check fails, so it asks through the real `ask` tool code."""

    def __init__(self, app: FastAPI, replies: dict[str, dict[str, Any]]) -> None:
        self._app = app
        self._replies = replies
        self.invocations: list[AgentInvocation] = []
        self.tool_reply = ""
        self.mcp_servers: dict[str, Any] = {}
        self.had_pause_clock = False

    def ensure_no_billed_credentials(self) -> None:
        return None

    async def run(
        self,
        inv: AgentInvocation,
        on_progress: ProgressFn,
        timeout_s: float | None = None,
        paused: PausedFn | None = None,
    ) -> ClaudeRunResult:
        self.invocations.append(inv)
        reply = self._replies.get(inv.agent, {})
        if inv.agent != "functionality-tester":
            return ClaudeRunResult(ok=True, structured=reply)
        assert inv.mcp_config is not None
        self.mcp_servers = json.loads(inv.mcp_config.read_text())["mcpServers"]
        self.had_pause_clock = paused is not None
        env = self.mcp_servers["developer"]["env"]
        settings = AskSettings(
            url=env["QA_ASK_URL"], agent=env["QA_ASK_AGENT"], source=env["QA_ASK_SOURCE"]
        )
        body = {
            "agent": settings.agent,
            "source": settings.source,
            "case_id": "TC-1",
            "question": "The page shows Draft, not Published. Is that expected?",
            "observed": "The status label reads Draft after saving",
            "failed_check": "Published",
        }
        transport = ASGITransport(app=self._app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            self.tool_reply = await ask_and_wait(client, settings, body)
        return ClaudeRunResult(ok=True, structured=reply, tool_calls=[FAILED_WAIT])


async def _run_and_answer(
    client: AsyncClient,
    app: FastAPI,
    settings: Settings,
    tmp_path: Path,
    answer: dict[str, Any],
) -> tuple[dict[str, Any], _AskingClaude]:
    await _setup_repo(settings, tmp_path)
    settings.mcp_backend_url = "http://test/api/v1"
    fake = _AskingClaude(app, _replies(["Publish"], [{"id": "TC-1", "status": "pass"}]))
    app.dependency_overrides[get_claude] = lambda: fake
    try:
        started = await client.post(
            "/api/v1/runs/check-change",
            json={"mode": "mocked", "flow": "Publish a post", "ask_on_failure": True},
        )
        run_id = started.json()["id"]
        paused = await _until(
            client, run_id, lambda d: any(q["status"] == "waiting" for q in d["questions"])
        )
        question = paused["questions"][0]
        assert question["case_id"] == "TC-1" and question["failed_check"] == "Published"
        response = await client.post(
            f"/api/v1/runs/{run_id}/questions/{question['id']}/answer", json=answer
        )
        assert response.status_code == 200
        assert response.json()["status"] == "answered"
        await app.state.run_manager.wait()
    finally:
        del app.dependency_overrides[get_claude]
    detail = (await client.get(f"/api/v1/runs/{run_id}")).json()
    return detail, fake


async def test_expected_answer_lets_the_agent_carry_on_and_clears_the_failed_check(
    client: AsyncClient, app: FastAPI, settings: Settings, tmp_path: Path
) -> None:
    detail, fake = await _run_and_answer(
        client, app, settings, tmp_path, {"expected": True, "note": "new posts start as drafts"}
    )
    assert "IS expected" in fake.tool_reply and "new posts start as drafts" in fake.tool_reply
    assert fake.had_pause_clock
    assert "developer" in fake.mcp_servers
    tester_prompt = next(i.prompt for i in fake.invocations if i.agent == "functionality-tester")
    assert "Ask the developer when something fails" in tester_prompt
    reporter_prompt = next(i.prompt for i in fake.invocations if i.agent == "qa-reporter")
    assert "Questions the executor asked the developer" in reporter_prompt
    assert "Answer: expected (new posts start as drafts)" in reporter_prompt

    assert detail["verdict"] == "PASS"
    tester = next(a for a in detail["agents"] if a["agent"] == "functionality-tester")
    assert tester["checks"][0]["passed"] is True
    assert "confirmed by you" in tester["checks"][0]["detail"]
    assert not any(f["title"].startswith("Recorded check failed") for f in detail["findings"])
    assert detail["questions"][0]["expected"] is True


async def test_not_expected_answer_keeps_the_failure(
    client: AsyncClient, app: FastAPI, settings: Settings, tmp_path: Path
) -> None:
    detail, fake = await _run_and_answer(client, app, settings, tmp_path, {"expected": False})
    assert "NOT expected" in fake.tool_reply
    assert detail["verdict"] == "FAILING"
    assert any(f["title"].startswith("Recorded check failed") for f in detail["findings"])


async def test_explanation_only_is_passed_to_the_agent(
    client: AsyncClient, app: FastAPI, settings: Settings, tmp_path: Path
) -> None:
    _, fake = await _run_and_answer(
        client, app, settings, tmp_path, {"note": "Click Publish, not Save"}
    )
    assert "The developer explained: Click Publish, not Save" in fake.tool_reply


async def test_runs_that_did_not_opt_in_get_no_ask_tool(
    client: AsyncClient, app: FastAPI, settings: Settings, tmp_path: Path
) -> None:
    from tests.api.test_runs_api import _FakeClaudeCode

    await _setup_repo(settings, tmp_path)
    fake = _FakeClaudeCode(_replies(["Publish"], [{"id": "TC-1", "status": "pass"}]))
    app.dependency_overrides[get_claude] = lambda: fake
    try:
        await client.post("/api/v1/runs/check-change", json={"mode": "mocked", "flow": "Publish"})
        await app.state.run_manager.wait()
    finally:
        del app.dependency_overrides[get_claude]
    tester = next(i for i in fake.invocations if i.agent == "functionality-tester")
    assert tester.mcp_config is not None
    assert "developer" not in json.loads(tester.mcp_config.read_text())["mcpServers"]
    assert "Ask the developer" not in tester.prompt
    assert "MCP_TOOL_TIMEOUT" not in tester.env


async def test_question_endpoints_refuse_what_they_cannot_do(
    client: AsyncClient, app: FastAPI
) -> None:
    manager: RunManager = app.state.run_manager
    record = manager.store.create("agent", "x", RunParams(ask_on_failure=True))
    body = {"agent": "functionality-tester", "source": "functionality-tester", "question": "Ok?"}

    not_running = await client.post(f"/api/v1/runs/{record.id}/questions", json=body)
    assert not_running.status_code == 409
    unknown_run = await client.post(
        "/api/v1/runs/20200101-000000-agent-abcdef/questions", json=body
    )
    assert unknown_run.status_code == 404
    unknown_question = await client.get(f"/api/v1/runs/{record.id}/questions/q1")
    assert unknown_question.status_code == 404
    answer_unknown = await client.post(
        f"/api/v1/runs/{record.id}/questions/q1/answer", json={"expected": True}
    )
    assert answer_unknown.status_code == 404


@pytest.mark.parametrize("answer", [{}, {"note": "   "}, {"expected": None}])
async def test_an_answer_needs_yes_no_or_an_explanation(
    client: AsyncClient, app: FastAPI, answer: dict[str, Any]
) -> None:
    manager: RunManager = app.state.run_manager
    record = manager.store.create("agent", "x", RunParams(ask_on_failure=True))
    response = await client.post(f"/api/v1/runs/{record.id}/questions/q1/answer", json=answer)
    assert response.status_code == 422


class _SilentTester(_AskingClaude):
    """The tester leaves a failed check behind and never asks about it."""

    async def run(
        self,
        inv: AgentInvocation,
        on_progress: ProgressFn,
        timeout_s: float | None = None,
        paused: PausedFn | None = None,
    ) -> ClaudeRunResult:
        self.invocations.append(inv)
        reply = self._replies.get(inv.agent, {})
        calls = [FAILED_WAIT] if inv.agent == "functionality-tester" else []
        return ClaudeRunResult(ok=True, structured=reply, tool_calls=calls)


async def _start_silent(
    client: AsyncClient, app: FastAPI, settings: Settings, tmp_path: Path
) -> tuple[str, _SilentTester]:
    await _setup_repo(settings, tmp_path)
    fake = _SilentTester(app, _replies(["Publish"], [{"id": "TC-1", "status": "pass"}]))
    app.dependency_overrides[get_claude] = lambda: fake
    started = await client.post(
        "/api/v1/runs/check-change",
        json={"mode": "mocked", "flow": "Publish a post", "ask_on_failure": True},
    )
    return started.json()["id"], fake


async def test_failed_checks_the_tester_left_behind_are_asked_before_the_report(
    client: AsyncClient, app: FastAPI, settings: Settings, tmp_path: Path
) -> None:
    run_id, fake = await _start_silent(client, app, settings, tmp_path)
    try:
        paused = await _until(
            client, run_id, lambda d: any(q["status"] == "waiting" for q in d["questions"])
        )
        question = paused["questions"][0]
        assert question["question"].startswith("This page check failed: text 'Published'")
        assert "qa-reporter" not in [i.agent for i in fake.invocations]  # report waits for you
        await client.post(
            f"/api/v1/runs/{run_id}/questions/{question['id']}/answer", json={"expected": True}
        )
        await app.state.run_manager.wait()
    finally:
        del app.dependency_overrides[get_claude]
    detail = (await client.get(f"/api/v1/runs/{run_id}")).json()
    assert detail["verdict"] == "PASS"
    assert detail["findings"] == []


async def test_a_left_behind_check_with_no_answer_still_fails_with_a_readable_finding(
    client: AsyncClient, app: FastAPI, settings: Settings, tmp_path: Path
) -> None:
    settings.ask_answer_timeout_s = 1
    run_id, _ = await _start_silent(client, app, settings, tmp_path)
    try:
        await app.state.run_manager.wait()
    finally:
        del app.dependency_overrides[get_claude]
    detail = (await client.get(f"/api/v1/runs/{run_id}")).json()
    assert detail["questions"][0]["status"] == "timed_out"
    assert detail["verdict"] == "FAILING"
    finding = detail["findings"][0]
    assert (
        finding["title"] == "Recorded check failed: text 'Published' is shown: not seen within 10 s"
    )
    assert finding["location"] == "During TC-1 · page check"
