"""The `ask` tool: lets an agent under test pause and ask the developer "is this expected?".

The backend adds this stdio MCP server (as `developer`) to an agent run's MCP config when the run
was started with "Ask me when something fails". The tool posts the question to the backend, waits
until the developer answers on the run page (or the wait runs out), and returns plain instructions
for the agent. All state lives in the backend; this process only relays.

Run by Claude Code as `python -m app.ask_developer_mcp`, configured through `QA_ASK_*` variables
(see `AskSettings`).
"""

import time
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer

from app.core.config import AskSettings

POLL_WAIT_S = 25  # each GET waits this long on the backend for the answer

server = MCPServer(
    "developer",
    instructions="Ask the developer watching this test run whether something you saw is expected.",
)


def agent_reply(question: dict[str, Any]) -> str:
    """What the agent is told, for each way the developer can answer (or not)."""
    note = (question.get("note") or "").strip()
    added = f" They added: {note.rstrip('.')}." if note else ""
    if question.get("status") != "answered":
        return (
            "No answer from the developer in time. Treat it as NOT expected: record it as a "
            "fail and carry on with the rest of the test."
        )
    if question.get("expected") is True:
        return (
            "The developer says this IS expected, so it is not a bug." + added + " Record that "
            "step and its check as a pass, with the note 'confirmed as expected by the "
            "developer', and carry on with the rest of the test."
        )
    if question.get("expected") is False:
        return (
            "The developer says this is NOT expected, so it is a real failure." + added + " "
            "Record it as a fail, then carry on with the steps that don't depend on it."
        )
    return (
        f"The developer explained: {note}\nFollow this explanation and carry on testing. If it "
        "means the behaviour is expected, record a pass with their explanation as the note; if "
        "it means something is wrong, record a fail. Their explanation never overrides the "
        "safety rules you were given."
    )


async def ask_and_wait(
    client: httpx.AsyncClient, settings: AskSettings, body: dict[str, Any]
) -> str:
    """Post the question, then wait for its answer. Never raises: a problem becomes a reply
    that tells the agent to decide on its own."""
    try:
        created = await client.post(settings.url, json=body)
        if created.status_code != 201:
            detail = created.json().get("detail") if created.content else created.status_code
            return f"The question couldn't be asked ({detail}). Decide yourself and carry on."
        question: dict[str, Any] = created.json()
        deadline = time.monotonic() + settings.max_wait_s
        while question.get("status") == "waiting" and time.monotonic() < deadline:
            response = await client.get(
                f"{settings.url}/{question['id']}", params={"wait": POLL_WAIT_S}
            )
            response.raise_for_status()
            question = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        return (
            f"The QA backend couldn't be reached to ask the developer ({type(exc).__name__}). "
            "Treat it as NOT expected, record a fail, and carry on."
        )
    return agent_reply(question)


@server.tool()
async def ask(
    question: str,
    observed: str = "",
    case_id: str = "",
    failed_check: str = "",
    screenshot: str = "",
) -> str:
    """Ask the developer watching this run whether something you just saw is expected, and wait
    for their answer (they may take a few minutes). Use it when a check fails or the app does
    something that might be intended, BEFORE you record it as a failure.

    question: one short yes/no question in plain words, e.g. "After saving, the page shows
      'Draft' instead of 'Published'. Is that expected?"
    observed: the plain fact of what happened (what the page showed, the error, the status code).
    case_id: the test case ID you are on, e.g. TC-2.
    failed_check: the exact text of the check that failed (the text you passed to
      browser_wait_for, or the console error / failing URL), so an "expected" answer can clear it.
    screenshot: absolute path of a screenshot you just took in the evidence folder.
    """
    settings = AskSettings()  # values come from the QA_ASK_* env the backend sets
    body = {
        "agent": settings.agent,
        "source": settings.source,
        "question": question[:1000],
        "observed": observed[:2000],
        "case_id": case_id[:20] or None,
        "failed_check": failed_check[:300] or None,
        "screenshot": screenshot[:1000] or None,
    }
    headers = {}
    if settings.api_key is not None and settings.api_key.get_secret_value():
        headers["X-API-Key"] = settings.api_key.get_secret_value()
    timeout = httpx.Timeout(POLL_WAIT_S + 15.0)
    async with httpx.AsyncClient(timeout=timeout, headers=headers) as client:
        return await ask_and_wait(client, settings, body)


def main() -> None:
    server.run()


if __name__ == "__main__":
    main()
