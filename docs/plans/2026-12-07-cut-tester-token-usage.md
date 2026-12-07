# Plan: Cut the Functionality tester's token usage

- **Date:** 2026-12-07
- **Status:** done
- **Sides:** backend
- **Ticket / request:** One testing round uses 25–30% of the subscription's usage limit. Take screenshots only on a failure or a question, and cut the other big costs.

## Goal

Measured on four "Run one agent" runs (8 cases each) on 2026-11-28 to 11-30, from the `result`
line of each `claude-stream.jsonl`: a round took 17.5–35.3M tokens ($3.84–12.11 at list price),
and the Functionality tester was 98–99% of it (129–215 model requests, context growing to
257–314k tokens). Every request re-reads the whole context, so usage grows with requests ×
context size.

Replaying those four streams under the new rules (estimate, `sim.py` in the session scratchpad):

| Run | Tester input before | No PNG/yml reads | + one call per case |
|---|---|---|---|
| 11-30 14:48 | 19.2M | 16.1M (−16%) | 11.7M (−39%) |
| 11-30 14:21 | 18.6M | 10.3M (−45%) | 5.5M (−70%) |
| 11-30 12:53 | 34.9M | 27.1M (−22%) | 7.3M (−79%) |
| 11-28 14:35 | 17.0M | 13.4M (−21%) | 5.2M (−69%) |

Removing per-step screenshots saves another 0.4–1.2M (2–4%). The screenshot was always taken in
the same request as an action, so removing it cuts only the screenshot's text result, not whole
requests.

- [ ] The tester takes a screenshot only when a check fails, the flow breaks, or before it asks
      the developer, never on a passing step (33–54 fewer screenshots per run).
- [ ] A screenshot taken for a question the developer answered "expected" is removed: not on the
      steps, findings or artifacts, and the file is deleted.
- [ ] "Run one agent" with the Functionality tester starts one tester call per approved case, as
      "Check my change" already does, so each call starts with a small context.
- [ ] Playwright MCP runs with `--image-responses omit`: screenshots are still saved to disk, but
      no image is sent to the model.
- [ ] The tester never opens PNG or Playwright `page-*.yml` snapshot files with `Read`, and takes a
      `browser_snapshot` only when it needs to find an element or the text for a check.

## Out of scope

- The Design reviewer still takes its full-page screenshots, because it has to compare them
  with the design. It uses Figma screenshots and `Read` on the design PNGs, so
  `--image-responses omit` would not stop it from seeing images it needs. The flag only
  controls Playwright MCP's own replies, and the Design reviewer uses Playwright's
  `browser_take_screenshot` only to save a file as evidence. Confirm during Build that it does
  not depend on seeing its page screenshot.
- Frontend: a step without a screenshot already renders without an image.

## Approach

1. `backend/qa/agents/functionality-tester.md`: rewrite step 1 and step 4 so screenshots are only
   for failures and questions, viewport only (no `fullPage`); add the `Read` and snapshot rules.
2. `backend/src/app/services/agents.py`
   - `write_mcp_config`: add `--image-responses omit` to the Playwright server, unless the agent's
     work requires seeing the page as an image (the Design reviewer).
   - `report_agent`: after the answers are final, find screenshots that belong only to questions
     answered "expected". Drop them from the step screenshots, finding evidence and artifacts,
     delete the files and clear `question.screenshot`.
   - `_ASK_RULES`: unchanged; it already says "take a screenshot and ask".
3. `backend/src/app/services/qa_lead.py`: factor the per-case tester call that "Check my change"
   builds into a helper, and use it in `run_single_agent` for the Functionality tester. Each call
   has its own evidence folder (`functionality-tester-<n>`) and its own `case_ids`, and keeps the
   run's `route`.

## File impact map

| File | Change |
|---|---|
| `backend/qa/agents/functionality-tester.md` | modify: screenshot, Read and snapshot rules |
| `backend/src/app/services/agents.py` | modify: MCP flag; drop screenshots of "expected" answers |
| `backend/src/app/services/qa_lead.py` | modify: one tester call per case in single-agent runs |
| `backend/tests/unit/test_agents.py` | add tests: MCP flag; screenshot drop |
| `backend/tests/api/test_staged_runs_api.py` | add test: single-agent run splits per case |

## Data / state delta

None. `Step.screenshot` and `DeveloperQuestion.screenshot` are already optional.

## Risks & tradeoffs

- Fewer screenshots in the report: passing steps no longer have one. That is the requested behaviour.
- Per-case calls repeat the start-up cost (about 16k tokens of system prompt and tools) and the
  page load for each case. That is still far less than re-reading a 300k context hundreds of times.
- A "Run one agent" run now shows one tester result per case, the same as "Check my change".
  "Save as test" already picks the first passing tester result.
- Deleting the screenshot of an "expected" answer can't be undone. That is the requested behaviour,
  and only screenshots no other question still needs are deleted.

## Approval needed for

None. There are no new dependencies and no API contract changes.

## Test plan

- Backend: `uv run ruff format --check . && uv run ruff check . && uv run mypy src tests && uv run pytest`
  - The Playwright MCP config has `--image-responses omit`.
  - A screenshot that belongs only to an "expected" answer is removed from steps and artifacts and
    deleted; one that a "not expected" question also uses is kept.
  - An 8-case "Run one agent" run with the Functionality tester calls the tester once per case,
    each with its own `case_ids` and evidence folder.
- Manual: rerun the same 8-case flow and compare the round's total tokens (the `result.usage`
  of every `claude-stream*.jsonl` in the run folder) with the 17.5–35.3M baseline.

## Result (measured 2026-12-07)

Run `20261207-125338-agent-e72e11`: the same task as `20261130-144833-agent-95ad36`, real mode,
asking the developer off.

| | Before | After |
|---|---|---|
| Tokens per round | 19.5M | 9.1M (−53%) |
| Largest tester context | 270k | 98k |
| Tester model requests | 132 | 189 |
| Screenshots / images to the model | 42 / 5 | 3 / 0 |
| Cache reads / cache writes / output | 19.1M / 0.31M / 70k | 8.4M / 0.60M / 80k |
| Price of the round (Sonnet, list) | $3.90 | $4.05 |

Tokens halved, but the price did not drop. Sonnet costs $0.10 per million to re-read cached
context, $4 to write new content into the cache and $10 for output. The per-case split removed
cheap re-reads, and each case logs in, opens its pages and snapshots them again, which adds new
content at $4. Next step to try: group 3–4 cases that share a login and pages into one call, and
shorten the tester's notes.
