# Plan: Ask the developer when a check fails

- **Date:** 2026-11-30
- **Status:** done (built 2026-11-30; real run with a live app not yet done)
- **Sides:** both
- **Ticket / request:** "When the tester fails somewhere, let it ask me whether that's expected. I answer yes / no or
  explain, and it carries on testing on that basis."

## Goal

While a Check my change or agent run is testing, an executor (Functionality tester, Design reviewer, API checker) that
hits a failure can pause and ask the developer "Is this expected?". The question appears on the run page (and in
`/qa-run` in the terminal). The developer answers **Yes, expected**, **No, it's a bug**, or writes an explanation.
The agent gets the answer straight away and carries on testing based on it.

- [x] Run form option "Ask me when something fails" (Check my change and agent runs), on by default in the dashboard.
- [x] The executor gets an `ask` tool only when the option is on. Calling it blocks until the developer answers or
      the wait runs out (`ASK_ANSWER_TIMEOUT_S`, default 15 min). No answer means "treat it as not expected".
- [x] Waiting for an answer doesn't count toward the agent's `CLAUDE_RUN_TIMEOUT_S`.
- [x] A failed recorded check that the developer confirmed as expected no longer fails the verdict (shown as passed,
      "expected, confirmed by you"). The reporter is told every answer, so it doesn't file expected behaviour as a
      finding and follows the developer's explanations.
- [x] Answered and unanswered questions stay on the run page as a record.

## Out of scope

- Asking from the planning/review/reporting roles (only executors ask).
- Answering from the Cursor/Antigravity MCP server (`app/mcp_server.py`): API callers default the option to off.
- Remembering answers across runs (Ignore with a reason already does that for findings).

## Approach

The agent runs inside `claude -p`, so the question has to travel from a tool call back to the backend:

1. `invoke_agent` adds a small stdio MCP server, `developer` (`python -m app.ask_developer_mcp`, same venv as the
   backend), to the run's MCP config when the run has `ask_on_failure`. Its `ask` tool POSTs the question to
   `/api/v1/runs/{id}/questions`, then long-polls `GET …/questions/{qid}?wait=25` until it is answered or timed out,
   and returns plain instructions for the agent ("The developer says this IS expected. Record a pass and carry on.").
2. `RunContext` stores questions in `run.json`, wakes the waiting poll when the developer answers, and keeps a pause
   clock. `ClaudeCode.run` pushes its deadline back by the paused time.
3. Questions left waiting when an agent call ends (for example, it was cancelled) are marked `timed_out`, so nothing
   waits forever.
4. `report_agent` turns failed checks matching an "expected" answer's `failed_check` text into passed checks, and the
   reporter's prompt lists every answer.

The ask server reads its own `QA_ASK_*` env (an `AskSettings` class in `core/config.py`), not `Settings`, because it
runs with the app under test as cwd, and that app's `.env` must not be loaded.

## File impact map

| File | Change |
|---|---|
| `backend/src/app/schemas/runs.py` | `DeveloperQuestion`, `AskRequest`, `AnswerRequest`; `RunRecord.questions`; `ask_on_failure` on params and requests |
| `backend/src/app/core/config.py` | `ask_answer_timeout_s`; `AskSettings` for the ask server |
| `backend/src/app/services/run_manager.py` | `RunContext.ask/answer/wait_for_answer/paused_seconds/close_questions`; `RunManager` wrappers |
| `backend/src/app/api/routes/runs.py` | three question routes |
| `backend/src/app/ask_developer_mcp.py` | new: the stdio MCP server with the `ask` tool |
| `backend/src/app/integrations/claude_code.py` | `AgentInvocation.env`; deadline extended by paused time |
| `backend/src/app/services/agents.py` | MCP config entry, prompt section, reporter context, `apply_answers` on checks |
| `backend/src/app/services/run_jobs.py` | pass `ask_on_failure` into `RunParams` |
| `backend/qa/agents/{functionality-tester,design-reviewer,api-checker}.md` | `developer` MCP server + `mcp__developer__ask` tool |
| `backend/.env.example` | `ASK_ANSWER_TIMEOUT_S` |
| `frontend/src/lib/api.ts` | types and calls |
| `frontend/src/components/run/developer-questions.tsx` | new: answer card + history |
| `frontend/src/components/run/run-report.tsx` | show it; rerun keeps the option |
| `frontend/src/components/start-run-form.tsx` | checkbox |
| `.claude/skills/qa-run/SKILL.md` (+ user-level copy) | send `ask_on_failure`, relay questions while polling |

## API contract

| Method | Path | Request | Response | Errors |
|---|---|---|---|---|
| POST | `/api/v1/runs/{id}/questions` | `{agent, source, case_id?, question, observed?, failed_check?, screenshot?}` | 201 `DeveloperQuestion` | 404 unknown run, 409 run not running / option off / too many questions, 422 |
| GET | `/api/v1/runs/{id}/questions/{qid}?wait=0..30` | | `DeveloperQuestion` (waits up to `wait` s for an answer) | 404 |
| POST | `/api/v1/runs/{id}/questions/{qid}/answer` | `{expected: bool \| null, note?: str}` (at least one) | `DeveloperQuestion` | 404, 409 not waiting any more, 422 |

`POST /runs/check-change` and `POST /runs/agent` take `ask_on_failure: bool = false` (stored in `params`).
`RunDetail.questions: DeveloperQuestion[]` (empty for older runs).

## Data / state delta

`run.json` gains `questions` and `params.ask_on_failure` (both defaulted, so older runs still load).

## Risks & tradeoffs

- A developer who walks away makes each question wait up to 15 minutes. Mitigation: the timeout is visible on the
  card and configurable, and the option can be unticked.
- The agent decides when to ask, so it may ask too often or too rarely. The prompt caps it at 3 questions per test case
  and the backend caps a run at 30.
- Matching an "expected" answer to a recorded check is by text (`failed_check` must appear in the check's detail).
  If the agent leaves it empty, the check still fails, but the reporter still sees the answer.

## Approval needed for

None. No new dependency (`mcp` and `httpx` are already used by `app/mcp_server.py`).

## Test plan

- Backend: `uv run pytest`. Cases: ask → answer → poll returns the answer; answer validation (422); answering twice
  (409); asking when the option is off (409); unknown run (404); timeout marks `timed_out`; `apply_answers` waives
  only matching failed checks; `agent_reply` text for each answer; MCP config includes `developer` only when asked;
  the claude deadline moves with paused time.
- Frontend: `npm test`. The question card sends yes / no / explanation, and shows answered questions read-only.
- Manual: a real Check my change against a page with a deliberate wrong expectation; answer from the dashboard.

## Follow-up (2026-11-30, after the first real run)

The first real run (SniffyNest, 8 cases) asked 3 questions and every case passed, but the verdict was FAILING
because of two recorded checks nobody asked about: a React #418 page error that the browser recorder caught, and a
`browser_wait_for('Asingh41')` that the tester left behind after confirming the order another way. Changes:

- Safety net: once the Functionality tester finishes, the backend asks about every failed recorded check that no
  question covered, and waits for the answers before the reporter runs (`ask_about_failed_checks`).
- The tester is told to ask about console and page errors, failed or repeated API calls, and checks it later found to
  be fine. It also reads the text for a check from a snapshot instead of guessing it.
- Check details lose Playwright's terminal colour codes and call log ("not seen within 10 s"). A recorded-check
  finding's location names the test cases, not the last line of the prompt.
- The reporter no longer writes a second finding for a failed recorded check.
