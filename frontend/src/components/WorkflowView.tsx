import { useEffect, useState } from "react";
import { getWorkflow, retry, type Workflow } from "../api";
import { isActive, STATUS, when } from "../format";
import { usePolling } from "../hooks";
import { Approval } from "./Approval";
import { History } from "./History";
import { Plan } from "./Plan";
import { StageTrack } from "./StageTrack";

function Outcome({ workflow, onRetry }: { workflow: Workflow; onRetry: () => void }) {
  const [error, setError] = useState("");
  const { status, result, approval } = workflow;

  if (status === "failed")
    return (
      <section className="outcome" data-status="failed" role="alert">
        <h2>This stopped before it was done</h2>
        <p>{workflow.error}</p>
        {error && <p className="problem">{error}</p>}
        <button
          className="primary"
          onClick={() =>
            retry(workflow.id)
              .catch((problem: Error) => setError(problem.message))
              .finally(onRetry)
          }
        >
          Retry from this step
        </button>
      </section>
    );

  if (status === "rejected")
    return (
      <section className="outcome" data-status="rejected">
        <h2>You rejected this plan</h2>
        <p>Nothing was written to GitHub.</p>
        {approval?.comment && <blockquote>{approval.comment}</blockquote>}
      </section>
    );

  if (status !== "completed" || !result) return null;
  if (result.actions.length === 0)
    return (
      <section className="outcome">
        <h2>No plan was made</h2>
        <p>{result.message}</p>
      </section>
    );
  return (
    <section className="outcome" data-status="completed">
      <h2>{workflow.dry_run ? "Dry run finished. Nothing was written to GitHub" : "Written to GitHub"}</h2>
      <ul>
        {result.actions.map((action) => (
          <li key={action.key}>
            {action.issue_url ? (
              <a href={action.issue_url} target="_blank" rel="noreferrer">
                #{action.issue_number} {action.title}
              </a>
            ) : (
              action.title
            )}
            {action.recovered && <small>An interrupted attempt had already created it, so it was not created twice.</small>}
          </li>
        ))}
      </ul>
    </section>
  );
}

export function WorkflowView({ id, onChange }: { id: string; onChange: () => void }) {
  const { data, error, refresh } = usePolling(
    id,
    (signal) => getWorkflow(id, signal),
    (latest) => {
      if (!latest) return 3000;
      if (isActive(latest.workflow.status)) return 1000;
      return latest.workflow.status === "awaiting_approval" ? 5000 : null;
    },
  );
  const changed = () => {
    refresh();
    onChange();
    window.scrollTo(0, 0); // the progress and the result are at the top
  };
  useEffect(() => {
    window.scrollTo(0, 0);
  }, []);

  if (!data)
    return (
      <div className="workflow">
        <a className="back" href="#/">
          All workflows
        </a>
        {error && <p role="alert">{error.message}</p>}
      </div>
    );

  const { workflow, history } = data;
  return (
    <article className="workflow">
      <a className="back" href="#/">
        All workflows
      </a>
      <header>
        <h1 data-long={workflow.request.length > 120}>{workflow.request}</h1>
        <p className="meta">
          <span className="status" data-status={workflow.status} role="status">
            {STATUS[workflow.status]}
          </span>
          {workflow.dry_run && <span>Dry run</span>}
          <time dateTime={workflow.created_at}>{when(workflow.created_at)}</time>
        </p>
      </header>
      <StageTrack workflow={workflow} history={history} />
      {error && (
        <p className="problem" role="alert">
          {error.message}
        </p>
      )}
      <Outcome workflow={workflow} onRetry={changed} />
      {workflow.proposal && <Plan proposal={workflow.proposal} />}
      {workflow.status === "awaiting_approval" && <Approval workflow={workflow} onDecided={changed} />}
      <History entries={history} />
    </article>
  );
}
