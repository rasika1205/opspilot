import { useState } from "react";
import { decide, type Workflow } from "../api";
import { plural } from "../format";

export function Approval({ workflow, onDecided }: { workflow: Workflow; onDecided: () => void }) {
  const actions = workflow.proposal?.actions ?? [];
  const [chosen, setChosen] = useState(() => new Set(actions.map((action) => action.key)));
  const [comment, setComment] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function send(decision: "approve" | "reject") {
    setBusy(true);
    setError("");
    try {
      await decide(workflow.id, decision, comment, decision === "approve" ? [...chosen] : undefined);
    } catch (problem) {
      setError((problem as Error).message);
      setBusy(false);
    }
    onDecided(); // also after an error: maybe someone decided in another window
  }

  const issues = plural(chosen.size, "issue");
  return (
    <section className="approval" aria-labelledby="approval-title">
      <h2 id="approval-title">{workflow.dry_run ? "This would be written to GitHub" : "This will be written to GitHub"}</h2>
      <ul className="actions">
        {actions.map((action) => (
          <li key={action.key}>
            <label className="check">
              <input
                type="checkbox"
                checked={chosen.has(action.key)}
                disabled={busy}
                onChange={(event) => {
                  const next = new Set(chosen);
                  if (event.target.checked) next.add(action.key);
                  else next.delete(action.key);
                  setChosen(next);
                }}
              />
              <span>New issue: {action.title}</span>
            </label>
            <details>
              <summary>Read the text</summary>
              <pre>{action.body}</pre>
            </details>
          </li>
        ))}
      </ul>
      <label htmlFor="comment">Comment (optional)</label>
      <textarea
        id="comment"
        rows={2}
        maxLength={2000}
        value={comment}
        disabled={busy}
        onChange={(event) => setComment(event.target.value)}
      />
      <p className="hint">The agents read your comment when they make later plans.</p>
      {error && (
        <p className="problem" role="alert">
          {error}
        </p>
      )}
      <div className="buttons">
        <button className="primary" disabled={busy || chosen.size === 0} onClick={() => void send("approve")}>
          {workflow.dry_run ? "Approve dry run" : `Approve and create ${issues}`}
        </button>
        <button disabled={busy} onClick={() => void send("reject")}>
          Reject plan
        </button>
      </div>
    </section>
  );
}
