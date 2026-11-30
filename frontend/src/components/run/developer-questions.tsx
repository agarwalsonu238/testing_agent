"use client";

import { useId, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  answerQuestion,
  runFileUrl,
  type DeveloperQuestion,
  type RunDetail,
} from "@/lib/api";

function answerLabel(q: DeveloperQuestion) {
  if (q.status === "timed_out")
    return "No answer in time (treated as not expected)";
  if (q.expected === true) return "Expected";
  if (q.expected === false) return "Not expected (a bug)";
  return "Explained";
}

function Origin({ q }: { q: DeveloperQuestion }) {
  return (
    <p className="text-xs text-muted-foreground">
      {q.agent}
      {q.case_id && ` · ${q.case_id}`} · asked{" "}
      {new Date(q.asked_at).toLocaleTimeString()}
    </p>
  );
}

/** One question the agent is waiting on: yes / no / an explanation, or an explanation with yes or no. */
function WaitingQuestion({
  runId,
  q,
  onAnswered,
}: {
  runId: string;
  q: DeveloperQuestion;
  onAnswered?: () => void;
}) {
  const noteId = useId();
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  function send(expected: boolean | null) {
    setBusy(true);
    setError(null);
    const trimmed = note.trim();
    answerQuestion(runId, q.id, {
      expected,
      ...(trimmed ? { note: trimmed } : {}),
    }).then(
      () => {
        setBusy(false);
        onAnswered?.();
      },
      (err: unknown) => {
        setError(err instanceof Error ? err.message : String(err));
        setBusy(false);
      },
    );
  }

  return (
    <article className="grid gap-3 rounded-xl border border-sky-600/30 bg-sky-500/10 p-4 text-sm">
      <div className="grid gap-1">
        <Origin q={q} />
        <p className="text-base font-medium">{q.question}</p>
        {q.observed && (
          <p>
            <span className="text-muted-foreground">What it saw: </span>
            {q.observed}
          </p>
        )}
        {q.failed_check && (
          <p>
            <span className="text-muted-foreground">Check that failed: </span>
            {q.failed_check}
          </p>
        )}
      </div>
      {q.screenshot && (
        <a
          href={runFileUrl(runId, q.screenshot)}
          target="_blank"
          rel="noreferrer"
          className="block w-fit max-w-full rounded-md border focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none"
        >
          {/* eslint-disable-next-line @next/next/no-img-element -- local run evidence served by the QA backend, sizes unknown */}
          <img
            src={runFileUrl(runId, q.screenshot)}
            alt={`Screenshot for ${q.id}`}
            className="max-h-64 max-w-full rounded-md object-contain object-top"
          />
        </a>
      )}
      <div className="grid gap-1">
        <label htmlFor={noteId} className="font-medium">
          Explain (optional)
        </label>
        <textarea
          id={noteId}
          value={note}
          onChange={(e) => setNote(e.target.value)}
          disabled={busy}
          rows={2}
          maxLength={2000}
          placeholder="e.g. New posts start as drafts; publish from the Review tab instead"
          className="w-full max-w-2xl rounded-md border bg-background px-3 py-2 text-sm focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none"
        />
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" onClick={() => send(true)} disabled={busy}>
          Yes, it&apos;s expected
        </Button>
        <Button
          size="sm"
          variant="outline"
          onClick={() => send(false)}
          disabled={busy}
        >
          No, it&apos;s a bug
        </Button>
        <Button
          size="sm"
          variant="ghost"
          onClick={() => send(null)}
          disabled={busy || !note.trim()}
        >
          Send explanation only
        </Button>
        {error && (
          <span role="alert" className="text-destructive">
            {error}
          </span>
        )}
      </div>
      <p className="text-xs text-muted-foreground">
        The agent waits for you. No answer by{" "}
        {new Date(q.expires_at).toLocaleTimeString()} counts as not expected.
      </p>
    </article>
  );
}

/** Questions agents asked during the run: the ones waiting on you first, then what you answered. */
export function DeveloperQuestions({
  run,
  onAnswered,
}: {
  run: RunDetail;
  onAnswered?: () => void;
}) {
  const questions = run.questions ?? [];
  if (questions.length === 0) return null;
  const waiting = questions.filter((q) => q.status === "waiting");
  const closed = questions.filter((q) => q.status !== "waiting");

  return (
    <section aria-labelledby="questions-heading" className="grid gap-3">
      <h2 id="questions-heading" className="text-lg font-semibold">
        {waiting.length > 0
          ? "The agent is asking you"
          : "Questions the agent asked you"}
      </h2>
      {waiting.map((q) => (
        <WaitingQuestion
          key={q.id}
          runId={run.id}
          q={q}
          onAnswered={onAnswered}
        />
      ))}
      {closed.length > 0 && (
        <ul className="grid gap-2">
          {closed.map((q) => (
            <li key={q.id} className="grid gap-1 rounded-lg border p-3 text-sm">
              <Origin q={q} />
              <p className="font-medium">{q.question}</p>
              <p>
                <span className="text-muted-foreground">Your answer: </span>
                {answerLabel(q)}
                {q.note && ` · ${q.note}`}
              </p>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
