"""Asking the developer mid-test: the ask tool's replies, answered checks, timeouts, deadlines."""

import asyncio
import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.ask_developer_mcp import agent_reply, ask_and_wait
from app.core.config import AskSettings, Settings
from app.core.errors import ConflictError
from app.integrations import claude_code
from app.integrations.claude_code import AgentInvocation, ClaudeCode
from app.schemas.runs import AskRequest, Check, DeveloperQuestion, RunParams
from app.services.agents import (
    apply_answers,
    drop_screenshots,
    expected_only_screenshots,
    write_mcp_config,
)
from app.services.findings import IgnoreList
from app.services.run_manager import RunContext
from app.services.run_store import RunStore

URL = "http://backend/api/v1/runs/r1/questions"


def _question(**update: Any) -> DeveloperQuestion:
    at = datetime.now(UTC)
    base = DeveloperQuestion(
        id="q1",
        agent="functionality-tester",
        source="functionality-tester-1",
        question="Is 'Draft' expected?",
        asked_at=at,
        expires_at=at + timedelta(minutes=5),
    )
    return base.model_copy(update=update)


def _ctx(tmp_path: Path, ask_on_failure: bool = True) -> RunContext:
    store = RunStore(tmp_path / "runs", 5)
    record = store.create("check-change", "t", RunParams(ask_on_failure=ask_on_failure))
    return RunContext(store, record, IgnoreList(tmp_path / "ignored.json"))


def _ask(case_id: str = "tc-1") -> AskRequest:
    return AskRequest(
        agent="functionality-tester",
        source="functionality-tester-1",
        case_id=case_id,
        question="The page says Draft. Is that expected?",
        failed_check="Published",
    )


# --- What the agent is told ---


def test_agent_reply_for_each_kind_of_answer() -> None:
    yes = agent_reply(
        _question(status="answered", expected=True, note="drafts come first").model_dump()
    )
    assert "IS expected" in yes and "drafts come first" in yes and "pass" in yes
    no = agent_reply(_question(status="answered", expected=False).model_dump())
    assert "NOT expected" in no and "fail" in no
    explained = agent_reply(_question(status="answered", note="Log in as admin first").model_dump())
    assert "Log in as admin first" in explained and "safety rules" in explained
    silent = agent_reply(_question(status="timed_out").model_dump())
    assert "No answer" in silent and "NOT expected" in silent


async def test_ask_and_wait_returns_the_answer_after_polling() -> None:
    answered = {**_question().model_dump(mode="json"), "status": "answered", "expected": True}
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.method == "POST":
            assert json.loads(request.content)["failed_check"] == "Published"
            return httpx.Response(201, json=_question().model_dump(mode="json"))
        return httpx.Response(200, json=answered)

    settings = AskSettings(url=URL, agent="functionality-tester", source="functionality-tester-1")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reply = await ask_and_wait(client, settings, {"failed_check": "Published"})
    assert "IS expected" in reply
    assert calls == ["POST /api/v1/runs/r1/questions", "GET /api/v1/runs/r1/questions/q1"]


async def test_ask_and_wait_never_raises_when_the_question_cannot_be_asked() -> None:
    settings = AskSettings(url=URL, agent="functionality-tester", source="functionality-tester-1")

    def refused(_: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"detail": "This run already asked 30 questions"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(refused)) as client:
        reply = await ask_and_wait(client, settings, {})
    assert "30 questions" in reply and "Decide yourself" in reply

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(down)) as client:
        reply = await ask_and_wait(client, settings, {})
    assert "couldn't be reached" in reply and "NOT expected" in reply


# --- Answers change the recorded checks ---


def test_apply_answers_clears_only_failed_checks_confirmed_as_expected() -> None:
    checks = [
        Check(source="browser_wait_for", passed=False, detail="text 'Published' is shown: timeout"),
        Check(source="console", passed=False, detail="Console error: boom"),
        Check(source="browser_wait_for", passed=True, detail="text 'Saved' is shown"),
    ]
    questions = [
        _question(status="answered", expected=True, failed_check="published", note="drafts"),
        _question(id="q2", status="answered", expected=False, failed_check="boom"),
        _question(id="q3", status="timed_out", failed_check="boom"),
    ]
    out = apply_answers(checks, questions)
    assert out[0].passed and "expected, confirmed by you: drafts" in out[0].detail
    assert not out[1].passed  # "not expected" and "no answer" leave a failure failing
    assert out[2] == checks[2]
    assert not checks[0].passed  # the input is not changed in place


def test_developer_server_is_only_configured_when_the_run_asks(tmp_path: Path) -> None:
    def servers(ask_env: dict[str, str] | None) -> dict[str, Any]:
        mcp = tmp_path / "mcp.json"
        write_mcp_config(
            mcp,
            settings=Settings(figma_mcp_url=None),
            servers=["developer"],
            output_dir=tmp_path,
            init_page=None,
            storage_state=None,
            viewport="390x844",
            ask_env=ask_env,
        )
        result: dict[str, Any] = json.loads(mcp.read_text())["mcpServers"]
        return result

    assert servers(None) == {}
    developer = servers({"QA_ASK_URL": URL})["developer"]
    assert developer["args"] == ["-m", "app.ask_developer_mcp"]
    assert developer["env"] == {"QA_ASK_URL": URL}


# --- The run side: asking, answering, timing out, the pause clock ---


async def test_answer_wakes_the_waiting_agent_and_stops_the_pause_clock(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    question = ctx.ask(_ask(), timeout_s=60)
    assert question.id == "q1" and question.case_id == "TC-1"
    waiting = asyncio.create_task(ctx.wait_for_answer("q1", 10))
    await asyncio.sleep(0.05)
    assert ctx.paused_seconds() > 0
    ctx.answer("q1", True, "fine")
    answered = await asyncio.wait_for(waiting, 1)
    assert answered.status == "answered" and answered.expected is True
    paused = ctx.paused_seconds()
    await asyncio.sleep(0.05)
    assert ctx.paused_seconds() == paused  # nothing is waiting any more
    with pytest.raises(ConflictError):
        ctx.answer("q1", False, None)  # already answered
    stored = ctx.store.load(ctx.record.id).questions[0]
    assert stored.status == "answered" and stored.note == "fine"


async def test_unanswered_question_times_out(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    ctx.ask(_ask(), timeout_s=0.1)
    question = await ctx.wait_for_answer("q1", 5)
    assert question.status == "timed_out"
    with pytest.raises(ConflictError):
        ctx.answer("q1", True, None)


def test_questions_left_waiting_are_closed_when_their_call_ends(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    ctx.ask(_ask(), timeout_s=60)
    ctx.close_questions("another-agent")
    statuses = [ctx.record.questions[0].status]
    ctx.close_questions("functionality-tester-1")
    statuses.append(ctx.record.questions[0].status)
    assert statuses == ["waiting", "timed_out"]


def test_asking_is_refused_when_the_run_did_not_opt_in(tmp_path: Path) -> None:
    with pytest.raises(ConflictError):
        _ctx(tmp_path, ask_on_failure=False).ask(_ask(), timeout_s=60)


def test_screenshot_outside_the_run_folder_is_dropped(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    inside = ctx.dir / "agent-output" / "step-1.png"
    inside.parent.mkdir(parents=True)
    inside.write_bytes(b"png")
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"png")
    kept = ctx.ask(_ask().model_copy(update={"screenshot": str(inside)}), 60)
    dropped = ctx.ask(_ask().model_copy(update={"screenshot": str(outside)}), 60)
    assert kept.screenshot == "agent-output/step-1.png"
    assert dropped.screenshot is None


# --- A screenshot taken only to ask is removed once the answer is "expected" ---


def test_only_screenshots_of_expected_answers_are_dropped() -> None:
    questions = [
        _question(id="q1", status="answered", expected=True, screenshot="a/step-1.png"),
        _question(id="q2", status="answered", expected=False, screenshot="a/step-2.png"),
        _question(id="q3", status="answered", expected=None, note="log in", screenshot="a/s3.png"),
        _question(id="q4", status="timed_out", screenshot="a/step-4.png"),
        # The same screenshot also backs a "not expected" answer, so it is kept.
        _question(id="q5", status="answered", expected=True, screenshot="a/step-2.png"),
    ]
    assert expected_only_screenshots(questions) == {"a/step-1.png"}


def test_dropping_a_screenshot_deletes_it_and_unlinks_its_question(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    shot = ctx.dir / "agent-output" / "functionality-tester-1" / "step-1.png"
    shot.parent.mkdir(parents=True)
    shot.write_bytes(b"png")
    kept = shot.with_name("step-2.png")
    kept.write_bytes(b"png")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"png")
    questions = [
        _question(id="q1", status="answered", expected=True, screenshot=ctx.rel(shot)),
        _question(id="q2", status="answered", expected=False, screenshot=ctx.rel(kept)),
    ]
    drop_screenshots(ctx, questions, {ctx.rel(shot), "../../outside.png"})
    assert not shot.exists() and kept.exists()
    assert outside.exists()  # never deletes anything outside the run folder
    assert [q.screenshot for q in questions] == [None, ctx.rel(kept)]


# --- Claude Code's timeout leaves out time spent waiting for the developer ---


def _slow_claude(tmp_path: Path) -> Path:
    script = tmp_path / "claude"
    result = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "ok"})
    script.write_text(f"#!/bin/sh\ncat > /dev/null\nsleep 1\necho '{result}'\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _invocation(tmp_path: Path) -> AgentInvocation:
    return AgentInvocation(
        prompt="p",
        cwd=tmp_path,
        agents_json="{}",
        agent="functionality-tester",
        allowed_tools=[],
        disallowed_tools=[],
        add_dirs=[],
        mcp_config=None,
        json_schema=None,
        raw_log=tmp_path / "raw.jsonl",
    )


async def test_claude_deadline_moves_back_by_the_paused_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude_code, "_DEADLINE_TICK_S", 0.05)
    claude = ClaudeCode(
        Settings(
            claude_bin=str(_slow_claude(tmp_path)),
            anthropic_api_key=None,
            anthropic_auth_token=None,
        )
    )
    cut = await claude.run(_invocation(tmp_path), lambda *_: None, timeout_s=0.5)
    assert not cut.ok and "didn't finish" in (cut.error or "")
    waited = await claude.run(
        _invocation(tmp_path), lambda *_: None, timeout_s=0.5, paused=lambda: 5.0
    )
    assert waited.ok, waited.error


# --- Failed checks the tester didn't ask about, and how they read ---


def test_wait_failure_reads_plainly_without_terminal_colour_codes() -> None:
    from app.integrations.claude_code import ToolCall
    from app.services.agents import checks_from_recording, checks_from_tool_calls

    log = (
        "### Error\nTimeoutError: Timeout 10000ms exceeded.\nCall log:\n"
        "\x1b[2m  - waiting for getByText('Asingh41').first() to be visible\x1b[22m"
    )
    calls = [
        ToolCall("1", "mcp__playwright__browser_wait_for", {"text": "Asingh41"}, log, True),
        ToolCall("2", "mcp__playwright__browser_wait_for", {"textGone": "Loading"}, log, True),
    ]
    details = [c.detail for c in checks_from_tool_calls(calls)]
    assert details == [
        "text 'Asingh41' is shown: not seen within 10 s",
        "text 'Loading' is gone: still shown after 10 s",
    ]
    line = json.dumps(
        {"type": "pageerror", "text": "\x1b[31mError: Minified React error #418\x1b[0m"}
    )
    recorded, _ = checks_from_recording([line], [])
    assert recorded[0].detail == "Page error: Error: Minified React error #418"


def test_only_failed_checks_nobody_asked_about_are_left() -> None:
    from app.services.agents import unasked_failed_checks

    checks = [
        Check(source="browser_wait_for", passed=False, detail="text 'Published' is shown: x"),
        Check(source="pageerror", passed=False, detail="Page error: React error #418"),
        Check(source="browser_wait_for", passed=True, detail="text 'Saved' is shown"),
    ]
    asked = [_question(status="answered", expected=False, failed_check="Published")]
    assert unasked_failed_checks(checks, asked) == [checks[1]]


def test_check_location_names_the_test_cases_not_the_prompt() -> None:
    from app.services.agents import check_location

    assert check_location(["tc-2"], "pageerror") == "During TC-2 · page error"
    assert (
        check_location(["TC-1", "TC-8"], "browser_wait_for") == "During TC-1 to TC-8 · page check"
    )
    assert check_location([], "network") == "During the test · API call"
