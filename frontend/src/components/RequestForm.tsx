import { useState } from "react";
import { startWorkflow } from "../api";

const EXAMPLES = ["Plan a sprint with 5 issues", "The 3 most urgent bugs, nothing that needs a week"];

export function RequestForm({ onStarted }: { onStarted: (id: string) => void }) {
  const [request, setRequest] = useState("");
  const [dryRun, setDryRun] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function start() {
    if (!request.trim() || busy) return;
    setBusy(true);
    setError("");
    try {
      const workflow = await startWorkflow(request, dryRun);
      setRequest("");
      onStarted(workflow.id);
    } catch (problem) {
      setError((problem as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <form
      className="request"
      onSubmit={(event) => {
        event.preventDefault();
        void start();
      }}
    >
      <label htmlFor="request">What should the sprint cover?</label>
      <textarea
        id="request"
        rows={3}
        maxLength={2000}
        value={request}
        onChange={(event) => setRequest(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) void start();
        }}
      />
      {!request && (
        <div className="examples">
          {EXAMPLES.map((example) => (
            <button key={example} type="button" onClick={() => setRequest(example)}>
              {example}
            </button>
          ))}
        </div>
      )}
      <label className="check">
        <input type="checkbox" checked={dryRun} onChange={(event) => setDryRun(event.target.checked)} />
        <span>
          Dry run
          <small>{dryRun ? "Nothing is written to GitHub, even if you approve" : "Approved issues are created on GitHub"}</small>
        </span>
      </label>
      {error && (
        <p className="problem" role="alert">
          {error}
        </p>
      )}
      <button className="primary" disabled={busy || !request.trim()}>
        {busy ? "Starting" : "Plan sprint"}
      </button>
    </form>
  );
}
