"""Runs one job at a time as an in-process asyncio task (a local single-developer tool: no queue).

The run folder is the job's visibility: events stream to `events.jsonl`, and a run that can't
finish ends as BLOCKED with a reason. Runs cut off by a restart are marked BLOCKED at startup.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from typing import Literal

from app.core.errors import BlockedError, ConflictError, NotFoundError, PreconditionError
from app.schemas.runs import (
    AgentResult,
    Artifact,
    AskRequest,
    DeveloperQuestion,
    EvidenceKind,
    Finding,
    RunEvent,
    RunKind,
    RunParams,
    RunRecord,
    RunStage,
)
from app.services.findings import (
    IgnoreList,
    combine_verdicts,
    fingerprint,
    verdict_from_findings,
)
from app.services.run_store import RunStore, now

logger = logging.getLogger(__name__)

Level = Literal["info", "warn", "error"]

# Most questions a single run may ask the developer; past this the agent decides on its own.
MAX_QUESTIONS = 30


class RunContext:
    """What a job uses to report progress and results. Writes go straight to the run folder."""

    def __init__(self, store: RunStore, record: RunRecord, ignore: IgnoreList) -> None:
        self.store = store
        self.record = record
        self.ignore = ignore
        self.dir: Path = store.run_dir(record.id).resolve()
        self._seq = len(store.read_events(record.id, 0))
        self._approved = asyncio.Event()
        self.skipped_case_ids: set[str] = set()
        self._answered: dict[str, asyncio.Event] = {}
        # Time spent waiting for the developer's answers, so agent timeouts can leave it out.
        self._paused_total = 0.0
        self._pause_started: float | None = None

    def event(self, message: str, level: Level = "info", source: str = "run") -> None:
        self._seq += 1
        self.store.append_event(
            self.record.id,
            RunEvent(seq=self._seq, at=now(), level=level, source=source, message=message),
        )

    def set_stage(self, stage: RunStage, activity: str | None = None) -> None:
        """Record where the pipeline is, so the run page can show it."""
        self.record.stage = stage
        self.record.activity = activity
        self.record.awaiting_approval = stage == "awaiting_approval"
        self.save()

    async def wait_for_approval(self) -> set[str]:
        """Pause until the developer approves; returns the case IDs they chose to skip."""
        self.set_stage("awaiting_approval", "Waiting for you to approve the test cases")
        self.event("Paused: waiting for you to approve the test cases", source="qa-lead")
        await self._approved.wait()
        return self.skipped_case_ids

    @property
    def waiting_for_approval(self) -> bool:
        return self.record.awaiting_approval and not self._approved.is_set()

    def approve(self, skip: set[str]) -> None:
        self.skipped_case_ids = skip
        self._approved.set()

    # --- Questions to the developer ("is this expected?") ---

    def paused_seconds(self) -> float:
        """Total seconds the run has spent waiting for an answer, including a wait in progress."""
        ongoing = 0.0 if self._pause_started is None else time.monotonic() - self._pause_started
        return self._paused_total + ongoing

    def ask(self, req: AskRequest, timeout_s: float) -> DeveloperQuestion:
        """Record an agent's question; it waits until `answer`, or `timeout_s` passes.

        Raises ConflictError when the run doesn't ask questions or has asked too many.
        """
        if not self.record.params.ask_on_failure:
            raise ConflictError("This run wasn't started with 'Ask me when something fails'")
        if len(self.record.questions) >= MAX_QUESTIONS:
            raise ConflictError(
                f"This run already asked {MAX_QUESTIONS} questions; decide without asking"
            )
        asked = now()
        question = DeveloperQuestion(
            id=f"q{len(self.record.questions) + 1}",
            agent=req.agent,
            source=req.source,
            case_id=(req.case_id or "").strip().upper() or None,
            question=req.question.strip(),
            observed=req.observed.strip(),
            failed_check=(req.failed_check or "").strip() or None,
            screenshot=self._evidence_path(req.screenshot),
            asked_at=asked,
            expires_at=asked + timedelta(seconds=timeout_s),
        )
        self.record.questions.append(question)
        self._answered[question.id] = asyncio.Event()
        self._update_pause()
        self.save()
        self.event(f"Waiting for your answer: {question.question}", "warn", question.agent)
        return question

    def answer(
        self, question_id: str, expected: bool | None, note: str | None
    ) -> DeveloperQuestion:
        """Store the developer's answer and wake the agent waiting for it.

        Raises NotFoundError for an unknown question, ConflictError when it isn't waiting.
        """
        question = self._question(question_id)
        self._expire_if_due(question)
        if question.status != "waiting":
            raise ConflictError("This question isn't waiting for an answer any more")
        question.status, question.expected = "answered", expected
        question.note, question.answered_at = note, now()
        verdict = {True: "expected", False: "not expected", None: "explained"}[expected]
        self.event(f"You answered {question.id}: {verdict}", source=question.agent)
        self._close(question)
        return question

    async def wait_for_answer(self, question_id: str, wait_s: float) -> DeveloperQuestion:
        """The question once answered or timed out, or as it is after `wait_s` seconds."""
        question = self._question(question_id)
        event = self._answered.get(question.id)
        remaining = (question.expires_at - now()).total_seconds()
        if question.status == "waiting" and event is not None and remaining > 0 and wait_s > 0:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(event.wait(), min(wait_s, remaining))
        self._expire_if_due(question)
        return question

    def close_questions(self, source: str | None = None) -> None:
        """Time out questions still waiting (all, or one agent call's) once nobody will read
        the answer: the call ended or the run is finishing."""
        for question in self.record.questions:
            if question.status == "waiting" and source in (None, question.source):
                question.status = "timed_out"
                self._close(question)

    def _question(self, question_id: str) -> DeveloperQuestion:
        found = next((q for q in self.record.questions if q.id == question_id), None)
        if found is None:
            raise NotFoundError("Question not found")
        return found

    def _expire_if_due(self, question: DeveloperQuestion) -> None:
        if question.status == "waiting" and now() >= question.expires_at:
            question.status = "timed_out"
            self.event(
                f"No answer to {question.id} in time; the agent treats it as not expected",
                "warn",
                question.agent,
            )
            self._close(question)

    def _close(self, question: DeveloperQuestion) -> None:
        event = self._answered.pop(question.id, None)
        if event is not None:
            event.set()
        self._update_pause()
        self.save()

    def _update_pause(self) -> None:
        waiting = any(q.status == "waiting" for q in self.record.questions)
        if waiting and self._pause_started is None:
            self._pause_started = time.monotonic()
        elif not waiting and self._pause_started is not None:
            self._paused_total += time.monotonic() - self._pause_started
            self._pause_started = None

    def _evidence_path(self, raw: str | None) -> str | None:
        """A screenshot path inside this run folder, relative to it; anything else is dropped."""
        if not raw or not raw.strip():
            return None
        path = Path(raw.strip())
        resolved = (path if path.is_absolute() else self.dir / path).resolve()
        try:
            rel = resolved.relative_to(self.dir)
        except ValueError:
            return None
        return rel.as_posix() if resolved.is_file() else None

    def add_findings(self, findings: list[Finding]) -> None:
        start = len(self.record.findings)
        for offset, finding in enumerate(findings, start=1):
            finding.id = f"f{start + offset}"
        self.ignore.apply(findings)
        self.record.findings.extend(findings)
        self.save()

    def add_agent_result(self, result: AgentResult) -> None:
        self.record.agents.append(result)
        self.save()

    def add_artifact(self, label: str, path: Path, kind: EvidenceKind) -> None:
        self.record.artifacts.append(Artifact(label=label, path=self.rel(path), kind=kind))
        self.save()

    def rel(self, path: Path) -> str:
        return path.resolve().relative_to(self.dir).as_posix()

    def save(self) -> None:
        self.store.save(self.record)

    def finish(self, blocked_reason: str | None = None) -> None:
        self.close_questions()
        record = self.record
        if blocked_reason:
            record.verdict = "BLOCKED"
            record.blocked_reason = blocked_reason
            self.event(f"BLOCKED: {blocked_reason}", level="error")
        elif record.verdict is None:
            if record.agents:
                combined = combine_verdicts(record.agents) or "PASS"
                # Findings outside agent results (e.g. a saved test) still count.
                if combined == "PASS" and verdict_from_findings(record.findings) == "FAILING":
                    combined = "FAILING"
                record.verdict = combined
            else:
                record.verdict = verdict_from_findings(record.findings)
        record.status = "finished"
        record.finished_at = now()
        record.awaiting_approval = False
        record.activity = None
        if record.stage is not None:
            record.stage = "done"
        self.save()
        self.event(f"Finished: {record.verdict}")


Job = Callable[[RunContext], Awaitable[None]]


class RunManager:
    def __init__(self, store: RunStore, ignore: IgnoreList) -> None:
        self.store = store
        self.ignore = ignore
        self._task: asyncio.Task[None] | None = None
        self._run_id: str | None = None
        self._ctx: RunContext | None = None

    @property
    def active_run_id(self) -> str | None:
        return self._run_id if self._task and not self._task.done() else None

    async def start(self, kind: RunKind, title: str, params: RunParams, job: Job) -> RunRecord:
        """Create the run folder and start `job` in the background.

        Raises ConflictError when another run is still active.
        """
        if self.active_run_id:
            raise ConflictError(
                f"Another run is in progress ({self.active_run_id}). Wait or cancel it."
            )
        record = await asyncio.to_thread(self.store.create, kind, title, params)
        ctx = RunContext(self.store, record, self.ignore)
        ctx.event(f"Started {title}")
        self._run_id = record.id
        self._ctx = ctx
        self._task = asyncio.create_task(self._execute(ctx, job), name=f"run-{record.id}")
        return record

    async def _execute(self, ctx: RunContext, job: Job) -> None:
        reason: str | None = None
        try:
            await job(ctx)
        except asyncio.CancelledError:
            self._finalize(ctx, "Cancelled by the developer")
            raise
        except (BlockedError, PreconditionError) as exc:
            reason = str(exc)
        except Exception:
            logger.exception("Run %s failed unexpectedly", ctx.record.id)
            reason = "Unexpected error in the QA agent backend (see the backend log)"
        self._finalize(ctx, reason)

    def _finalize(self, ctx: RunContext, reason: str | None) -> None:
        try:
            ctx.finish(reason)
            self.store.prune()
        except Exception:
            logger.exception("Could not finalize run %s", ctx.record.id)

    async def cancel(self, run_id: str) -> None:
        record = await self.get(run_id)
        if record.status != "running" or self.active_run_id != run_id or self._task is None:
            raise ConflictError("This run isn't running")
        self._task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(self._task), 15)
        except (TimeoutError, asyncio.CancelledError):
            logger.warning("Run %s is slow to stop after cancel", run_id)

    async def approve(self, run_id: str, skip: list[str]) -> None:
        """Resume a run that is waiting for the developer to approve its test cases.

        Raises ConflictError when the run isn't waiting, NotFoundError for an unknown run.
        """
        await self.get(run_id)  # 404 for an unknown run
        ctx = self._ctx
        if ctx is None or ctx.record.id != run_id or not ctx.waiting_for_approval:
            raise ConflictError("This run isn't waiting for approval")
        ctx.approve({c.strip().upper() for c in skip})

    def _running_ctx(self, run_id: str) -> RunContext | None:
        ctx = self._ctx
        if ctx is None or ctx.record.id != run_id or self.active_run_id != run_id:
            return None
        return ctx

    async def ask(self, run_id: str, req: AskRequest, timeout_s: float) -> DeveloperQuestion:
        """An agent of the active run asks the developer a question.

        Raises NotFoundError for an unknown run, ConflictError when it isn't running or can't ask.
        """
        await self.get(run_id)
        ctx = self._running_ctx(run_id)
        if ctx is None:
            raise ConflictError("This run isn't running")
        return ctx.ask(req, timeout_s)

    async def question(self, run_id: str, question_id: str, wait_s: float) -> DeveloperQuestion:
        """A question of a run; while it is waiting, wait up to `wait_s` seconds for the answer.

        Raises NotFoundError for an unknown run or question.
        """
        ctx = self._running_ctx(run_id)
        if ctx is not None:
            return await ctx.wait_for_answer(question_id, wait_s)
        record = await self.get(run_id)
        found = next((q for q in record.questions if q.id == question_id), None)
        if found is None:
            raise NotFoundError("Question not found")
        return found

    async def answer(
        self, run_id: str, question_id: str, expected: bool | None, note: str | None
    ) -> DeveloperQuestion:
        """The developer answers a waiting question; the agent that asked carries on.

        Raises NotFoundError (run or question), ConflictError when it isn't waiting any more.
        """
        record = await self.get(run_id)
        ctx = self._running_ctx(run_id)
        if ctx is None:
            if not any(q.id == question_id for q in record.questions):
                raise NotFoundError("Question not found")
            raise ConflictError("This run has finished, so the question can't be answered now")
        return ctx.answer(question_id, expected, note)

    async def wait(self) -> None:
        """Wait for the active run (tests and shutdown)."""
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)

    async def shutdown(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await self.wait()

    async def get(self, run_id: str) -> RunRecord:
        return await asyncio.to_thread(self.store.load, run_id)

    async def all_runs(self) -> list[RunRecord]:
        return await asyncio.to_thread(self.store.all_runs)

    async def events(self, run_id: str, after: int) -> list[RunEvent]:
        return await asyncio.to_thread(self.store.read_events, run_id, after)

    async def file(self, run_id: str, rel: str) -> Path:
        return await asyncio.to_thread(self.store.file_path, run_id, rel)

    async def decide(
        self, run_id: str, finding_id: str, accept: bool, reason: str | None
    ) -> Finding:
        """Accept (a bug to fix) or ignore (with a reason, remembered for later runs) a finding."""
        record = await self.get(run_id)
        if record.status == "running":
            raise ConflictError("Wait until the run finishes before deciding on its findings")
        finding = next((f for f in record.findings if f.id == finding_id), None)
        if finding is None:
            raise NotFoundError("Finding not found")
        finding.fingerprint = finding.fingerprint or fingerprint(finding)
        if accept:
            finding.status, finding.ignore_reason = "accepted", None
        else:
            finding.status, finding.ignore_reason = "ignored", reason
            await asyncio.to_thread(self.ignore.add, finding, reason or "")
        await asyncio.to_thread(self.store.save, record)
        return finding
