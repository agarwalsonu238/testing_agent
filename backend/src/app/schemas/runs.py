from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

Verdict = Literal["PASS", "FAILING", "BLOCKED"]
Severity = Literal["High", "Medium", "Warning"]
FailureCategory = Literal[
    "approved change", "needs approval", "regression", "automation issue", "environment"
]
RunKind = Literal["quick-scan", "check-change", "agent", "save-test", "saved-test"]
RunStatus = Literal["running", "finished"]
# Where a Check my change / agent run is in the pipeline (None for runs that have no pipeline).
RunStage = Literal["planning", "reviewing", "awaiting_approval", "running", "reporting", "done"]
RunMode = Literal["mocked", "real"]
FindingStatus = Literal["open", "accepted", "ignored"]
EvidenceKind = Literal["screenshot", "design", "console", "network", "code", "log", "trace"]
StepStatus = Literal["pass", "fail", "skipped"]

AGENT_NAME_PATTERN = r"^[a-z][a-z0-9-]{1,40}$"


class Evidence(BaseModel):
    kind: EvidenceKind
    label: str
    path: str | None = None  # relative to the run folder; served by GET /runs/{id}/files/{path}
    text: str | None = None


class Finding(BaseModel):
    id: str
    agent: str  # "quick-scan", "saved-test" or an agent name
    title: str
    severity: Severity
    category: FailureCategory
    location: str  # e.g. "/pricing · mobile", "plans.py:42", "Pricing flow · step 4"
    expected: str = ""
    actual: str = ""
    suggested_fix: str | None = None
    evidence: list[Evidence] = []
    status: FindingStatus = "open"
    ignore_reason: str | None = None
    fingerprint: str = ""


class Step(BaseModel):
    index: int
    description: str
    status: StepStatus
    screenshot: str | None = None
    note: str | None = None


class Check(BaseModel):
    """A pass/fail check recorded by Playwright (never the model's own words)."""

    source: str  # e.g. "browser_wait_for", "console", "network", "pageerror"
    passed: bool
    detail: str


class AgentResult(BaseModel):
    agent: str
    task: str
    verdict: Verdict
    summary: str = ""
    blocked_reason: str | None = None
    steps: list[Step] = []
    checks: list[Check] = []
    duration_s: float | None = None
    # Relative to the run folder (e.g. "agent-output/functionality-tester-2"): where this
    # agent's evidence and recorded Playwright code live. Distinguishes repeat calls to the same
    # agent within one run (one per test case scenario) from each other.
    work_dir: str = ""


CaseStatus = Literal["planned", "pass", "fail", "blocked", "skipped"]
# What the test-case reviewer decided about a case (None when no review ran).
CaseReview = Literal["approved", "rewritten", "rejected"]


class TestCase(BaseModel):
    """One planned test case. The QA Lead writes all of them before any agent runs; the agent
    then executes them and reports a result per case ID."""

    __test__ = False  # not a pytest class

    id: str  # TC-1, TC-2 ...
    title: str
    agent: str  # the agent that executes it
    steps: list[str] = []
    expected: str = ""
    status: CaseStatus = "planned"
    note: str | None = None
    # Set when the test-case reviewer rewrote this case (what changed) or rejected it (why);
    # None for a case the reviewer approved unchanged, or when no review ran.
    review_note: str | None = None
    review_status: CaseReview | None = None


class Artifact(BaseModel):
    label: str
    path: str
    kind: EvidenceKind


class SavedTestInfo(BaseModel):
    test_id: str
    file: str
    branch: str
    commit: str | None = None
    pr_url: str | None = None
    pushed: bool = False


class RunParams(BaseModel):
    mode: RunMode = "mocked"
    app_url: str | None = None  # per-run target; None = the server's APP_URL
    app_repo_path: str | None = None  # per-run target; None = the server's APP_REPO_PATH
    agent: str | None = None
    task: str | None = None
    route: str | None = None
    flow: str | None = None
    base_ref: str | None = None
    source_run_id: str | None = None
    test_id: str | None = None
    approve_plan: bool = False  # pause for the developer to approve the reviewed test cases
    # Let executors pause and ask the developer whether a failure is expected.
    ask_on_failure: bool = False


class ApiField(BaseModel):
    key: str  # e.g. "data[].price"
    type: str  # e.g. "number", "string or null"
    example: str = ""


ApiEffect = Literal["changes result", "changes order", "no visible effect", "rejected", "error"]


class ApiParam(BaseModel):
    name: str
    value: str  # the value that was tried
    effect: ApiEffect
    detail: str = ""


class ApiReference(BaseModel):
    """What the QA backend measured by calling one GET endpoint (shown as a Swagger-style table)."""

    url: str
    status: int | None = None
    content_type: str = ""
    time_ms: int | None = None
    size_bytes: int | None = None
    is_json: bool = False
    error: str | None = None  # set when the endpoint could not be reached
    item_count: int | None = None  # items in the main list of the response
    total: int | None = None  # total reported by the API's pagination, when there is one
    fields: list[ApiField] = []
    params: list[ApiParam] = []
    raw_file: str | None = None  # relative to the run folder


QuestionStatus = Literal["waiting", "answered", "timed_out"]


class DeveloperQuestion(BaseModel):
    """An executor asked the developer, mid-test, whether something it saw is expected."""

    id: str  # q1, q2 ...
    agent: str  # e.g. "functionality-tester"
    source: str  # the agent call's evidence folder, e.g. "functionality-tester-2"
    case_id: str | None = None
    question: str
    observed: str = ""
    # Text of the recorded check this is about (e.g. the browser_wait_for text). An "expected"
    # answer turns a failed check containing this text into a passed one.
    failed_check: str | None = None
    screenshot: str | None = None  # relative to the run folder
    asked_at: datetime
    expires_at: datetime
    status: QuestionStatus = "waiting"
    expected: bool | None = None  # None: not answered, or answered with an explanation only
    note: str | None = None
    answered_at: datetime | None = None


class RunRecord(BaseModel):
    """Everything stored in a run folder's `run.json`."""

    id: str
    kind: RunKind
    title: str
    status: RunStatus = "running"
    verdict: Verdict | None = None
    blocked_reason: str | None = None
    started_at: datetime
    finished_at: datetime | None = None
    params: RunParams = RunParams()
    plan_summary: str | None = None  # QA Lead's plan
    test_cases: list[TestCase] = []  # planned first, stored in test-cases.json in the run folder
    agents: list[AgentResult] = []
    findings: list[Finding] = []
    artifacts: list[Artifact] = []
    api_references: list[ApiReference] = []
    saved_test: SavedTestInfo | None = None
    stage: RunStage | None = None
    activity: str | None = None  # one line on what the run is doing right now
    awaiting_approval: bool = False  # paused until the developer approves the test cases
    reviewer: str | None = None  # who reviewed the test cases, e.g. "Gemini (gemini-2.5-pro)"
    questions: list[DeveloperQuestion] = []  # asked mid-test when ask_on_failure is on


class RunCounts(BaseModel):
    open: int
    total: int


class RunSummary(BaseModel):
    id: str
    kind: RunKind
    title: str
    status: RunStatus
    verdict: Verdict | None
    started_at: datetime
    finished_at: datetime | None
    mode: RunMode
    counts: RunCounts


class RunDetail(RunRecord):
    counts: RunCounts
    report_summary: str  # Markdown for the PR description
    can_save_as_test: bool


class RunEvent(BaseModel):
    seq: int
    at: datetime
    level: Literal["info", "warn", "error"] = "info"
    source: str
    message: str


class RunEventsResponse(BaseModel):
    events: list[RunEvent]
    done: bool


# --- Requests ---


class TargetRequest(BaseModel):
    """Which project to test. Both optional: omitted fields fall back to the server's
    APP_URL / APP_REPO_PATH, so one QA agent can test any project, run by run."""

    app_url: str | None = Field(default=None, max_length=500, pattern=r"^https?://\S+$")
    app_repo_path: str | None = Field(default=None, max_length=1000)


class QuickScanRequest(TargetRequest):
    mode: RunMode = "mocked"


class CheckChangeRequest(TargetRequest):
    mode: RunMode = "mocked"
    base_ref: str | None = Field(default=None, max_length=200, pattern=r"^[\w./~^@{}-]+$")
    flow: str | None = Field(default=None, max_length=4000)
    approve_plan: bool = False
    ask_on_failure: bool = False


class AgentRunRequest(TargetRequest):
    agent: str = Field(pattern=AGENT_NAME_PATTERN)
    task: str = Field(min_length=3, max_length=4000)
    route: str | None = Field(default=None, pattern=r"^/[^\s]*$", max_length=300)
    mode: RunMode = "mocked"
    approve_plan: bool = False
    ask_on_failure: bool = False


class ApproveRequest(BaseModel):
    """The developer's go-ahead for the reviewed test cases; `skip` lists case IDs not to run."""

    skip: list[str] = Field(default_factory=list, max_length=200)


class AskRequest(BaseModel):
    """Sent by the `ask` tool an executor calls (see app/ask_developer_mcp.py)."""

    agent: str = Field(pattern=AGENT_NAME_PATTERN)
    source: str = Field(pattern=r"^[a-z][a-z0-9-]{1,60}$")
    case_id: str | None = Field(default=None, max_length=20)
    question: str = Field(min_length=3, max_length=1000)
    observed: str = Field(default="", max_length=2000)
    failed_check: str | None = Field(default=None, max_length=300)
    screenshot: str | None = Field(default=None, max_length=1000)


class AnswerRequest(BaseModel):
    """The developer's answer: yes (expected) / no (a bug), an explanation, or both."""

    expected: bool | None = None
    note: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def _needs_something(self) -> "AnswerRequest":
        if self.expected is None and not (self.note and self.note.strip()):
            raise ValueError("Answer yes or no, or write an explanation")
        return self


class SaveTestRequest(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    folder: Literal["isolated", "live"] | None = None


class FindingDecision(BaseModel):
    decision: Literal["accept", "ignore"]
    reason: str | None = Field(default=None, max_length=300)

    @model_validator(mode="after")
    def _ignore_needs_reason(self) -> "FindingDecision":
        if self.decision == "ignore" and not (self.reason and self.reason.strip()):
            raise ValueError("Ignoring a finding needs a one-line reason")
        return self


class FindingItem(Finding):
    run_id: str
    run_title: str
    run_started_at: datetime
