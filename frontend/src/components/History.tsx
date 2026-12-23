import type { HistoryEntry } from "../api";
import { clock, duration, NAMES, plural } from "../format";

const KINDS: Record<HistoryEntry["kind"], string> = {
  step: "Step",
  agent: "Agent",
  tool: "Tool",
  approval: "You",
  action: "GitHub",
};

const STATES: Record<string, string> = {
  running: "Running",
  failed: "Failed",
  interrupted: "Interrupted",
  intent: "Started",
  dry_run: "Dry run",
};

function Data({ label, value }: { label: string; value: unknown }) {
  if (value === null || value === undefined || value === "") return null;
  return (
    <div className="data">
      <h4>{label}</h4>
      <pre>{typeof value === "string" ? value : JSON.stringify(value, null, 2)}</pre>
    </div>
  );
}

function name(entry: HistoryEntry) {
  if (entry.kind === "approval") return entry.name === "approve" ? "Approved the plan" : "Rejected the plan";
  if (entry.kind === "tool") return <code>{entry.name}</code>;
  return NAMES[entry.name] ?? entry.name;
}

export function History({ entries }: { entries: HistoryEntry[] }) {
  if (entries.length === 0) return null;
  const agents = entries.filter((entry) => entry.kind === "agent").length;
  const tokens = entries.reduce((sum, entry) => sum + (entry.tokens ?? 0), 0);
  return (
    <section className="history" aria-labelledby="history-title">
      <h2 id="history-title">History</h2>
      <p className="hint">
        {plural(agents, "agent call")}
        {tokens > 0 && `, ${plural(tokens, "token")}`}
      </p>
      <ol>
        {entries.map((entry) => (
          <li key={`${entry.started_at} ${entry.kind} ${entry.name}`} data-kind={entry.kind} data-status={entry.status}>
            <details>
              <summary>
                <time dateTime={entry.started_at}>{clock(entry.started_at)}</time>
                <span className="kind">{KINDS[entry.kind]}</span>
                <span className="entry-name">{name(entry)}</span>
                <span className="entry-note">{STATES[entry.status] ?? duration(entry)}</span>
              </summary>
              {entry.error && <p className="problem">{entry.error}</p>}
              <Data label="Got" value={entry.input} />
              <Data label="Gave" value={entry.output} />
            </details>
          </li>
        ))}
      </ol>
    </section>
  );
}
