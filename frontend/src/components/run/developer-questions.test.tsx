import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { DeveloperQuestions } from "./developer-questions";
import type { DeveloperQuestion, RunDetail } from "@/lib/api";

afterEach(() => vi.unstubAllGlobals());

const question = (over: Partial<DeveloperQuestion>): DeveloperQuestion => ({
  id: "q1",
  agent: "functionality-tester",
  source: "functionality-tester-1",
  case_id: "TC-1",
  question: "The page shows Draft, not Published. Is that expected?",
  observed: "The status label reads Draft",
  failed_check: "Published",
  screenshot: null,
  asked_at: "2026-11-30T10:00:00Z",
  expires_at: "2026-11-30T10:15:00Z",
  status: "waiting",
  expected: null,
  note: null,
  answered_at: null,
  ...over,
});

const run = (questions: DeveloperQuestion[]) =>
  ({ id: "r1", questions }) as unknown as RunDetail;

function stubFetch() {
  const fetchMock = vi.fn(
    async () => new Response(JSON.stringify({}), { status: 200 }),
  );
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function sentBody(fetchMock: ReturnType<typeof stubFetch>) {
  const [url, init] = fetchMock.mock.calls[0] as unknown as [
    string,
    RequestInit,
  ];
  return { url, body: JSON.parse(init.body as string) as unknown };
}

describe("DeveloperQuestions", () => {
  it("renders nothing when the agent asked nothing", () => {
    const { container } = render(<DeveloperQuestions run={run([])} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("answers yes with the optional explanation and tells the page to reload", async () => {
    const fetchMock = stubFetch();
    const onAnswered = vi.fn();
    render(
      <DeveloperQuestions run={run([question({})])} onAnswered={onAnswered} />,
    );
    expect(
      screen.getByRole("heading", { name: "The agent is asking you" }),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Explain (optional)"), {
      target: { value: " drafts come first " },
    });
    fireEvent.click(screen.getByRole("button", { name: "Yes, it's expected" }));
    await waitFor(() => expect(onAnswered).toHaveBeenCalled());
    const { url, body } = sentBody(fetchMock);
    expect(url).toMatch(/\/runs\/r1\/questions\/q1\/answer$/);
    expect(body).toEqual({ expected: true, note: "drafts come first" });
  });

  it("answers no without a note", async () => {
    const fetchMock = stubFetch();
    render(<DeveloperQuestions run={run([question({})])} />);
    fireEvent.click(screen.getByRole("button", { name: "No, it's a bug" }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(sentBody(fetchMock).body).toEqual({ expected: false });
  });

  it("sends an explanation only once one is written", async () => {
    const fetchMock = stubFetch();
    render(<DeveloperQuestions run={run([question({})])} />);
    const explainOnly = screen.getByRole("button", {
      name: "Send explanation only",
    });
    expect(explainOnly).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Explain (optional)"), {
      target: { value: "Click Publish" },
    });
    fireEvent.click(explainOnly);
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(sentBody(fetchMock).body).toEqual({
      expected: null,
      note: "Click Publish",
    });
  });

  it("shows the backend's error when the answer is refused", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(
            JSON.stringify({
              detail: "This question isn't waiting for an answer any more",
            }),
            { status: 409 },
          ),
      ),
    );
    render(<DeveloperQuestions run={run([question({})])} />);
    fireEvent.click(screen.getByRole("button", { name: "Yes, it's expected" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("isn't waiting");
  });

  it("lists answered and timed-out questions read-only", () => {
    render(
      <DeveloperQuestions
        run={run([
          question({ status: "answered", expected: false, note: "real bug" }),
          question({ id: "q2", status: "timed_out" }),
        ])}
      />,
    );
    expect(
      screen.getByRole("heading", { name: "Questions the agent asked you" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/Not expected \(a bug\)/)).toHaveTextContent(
      "real bug",
    );
    expect(screen.getByText(/No answer in time/)).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });
});
