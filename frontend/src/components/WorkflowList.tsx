import type { WorkflowSummary } from "../api";
import { STATUS, when } from "../format";

export function WorkflowList({ workflows, selected }: { workflows: WorkflowSummary[] | null; selected: string | null }) {
  if (!workflows) return null;
  return (
    <nav className="list" aria-label="Workflows">
      <h2>Workflows</h2>
      {workflows.length === 0 && <p className="hint">Your plans will be listed here.</p>}
      <ul>
        {workflows.map((workflow) => (
          <li key={workflow.id}>
            <a href={`#/w/${workflow.id}`} aria-current={workflow.id === selected ? "page" : undefined}>
              <span className="list-request">{workflow.request}</span>
              <span className="list-meta">
                <span className="status" data-status={workflow.status}>
                  {STATUS[workflow.status]}
                </span>
                {workflow.dry_run && <span>Dry run</span>}
                <time dateTime={workflow.created_at}>{when(workflow.created_at)}</time>
              </span>
            </a>
          </li>
        ))}
      </ul>
    </nav>
  );
}
