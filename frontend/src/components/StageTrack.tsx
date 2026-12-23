import type { HistoryEntry, Workflow } from "../api";

const STAGES = [
  { label: "Request", names: ["coordinator", "route_request", "decline"] },
  { label: "Repository", names: ["read_repository"] },
  { label: "Issues", names: ["issue_agent", "check_findings"] },
  { label: "Plan", names: ["planning_agent", "make_plan"] },
  { label: "Review", names: ["review_agent", "check_review"] },
];

type State = "done" | "active" | "failed" | "pending";

/** Where the workflow is. The gate stands between the part that only reads and the part that writes. */
export function StageTrack({ workflow, history }: { workflow: Workflow; history: HistoryEntry[] }) {
  const { status, approval, proposal } = workflow;
  const last = history.findLast((entry) => entry.kind === "step" || entry.kind === "agent");
  const current = Math.max(
    0,
    STAGES.findIndex((stage) => last && stage.names.includes(last.name)),
  );
  const planned = proposal !== null;

  function stateOf(index: number): State {
    if (planned || index < current) return "done";
    if (index > current) return "pending";
    return status === "failed" ? "failed" : status === "running" ? "active" : "done";
  }

  const gate = approval ? (approval.decision === "approve" ? "open" : "shut") : planned ? "waiting" : "closed";
  const writing: State =
    gate !== "open" ? "pending" : status === "completed" ? "done" : status === "failed" ? "failed" : "active";
  const gateLabel = { open: "Approved", shut: "Rejected", waiting: "Your approval", closed: "Your approval" }[gate];

  return (
    <div className="track">
      <ol>
        {STAGES.map((stage, index) => (
          <li key={stage.label} data-state={stateOf(index)} aria-current={stateOf(index) === "active" ? "step" : undefined}>
            <span className="stage">{stage.label}</span>
          </li>
        ))}
        <li className="gate" data-gate={gate} aria-current={gate === "waiting" ? "step" : undefined}>
          <span className="bars" aria-hidden="true">
            <i />
            <i />
          </span>
          <span className="stage">{gateLabel}</span>
        </li>
        <li data-state={writing} aria-current={writing === "active" ? "step" : undefined}>
          <span className="stage">GitHub</span>
        </li>
      </ol>
      <p className="zones" aria-hidden="true">
        <span>Only reads</span>
        <span>{workflow.dry_run ? "Dry run" : "Writes"}</span>
      </p>
    </div>
  );
}
