import type { Proposal } from "../api";
import { issueUrl, plural } from "../format";

function Meter({ label, value }: { label: string; value: number }) {
  return (
    <span className="meter">
      <span className="meter-label">
        {label} {value}/5
      </span>
      <span className="meter-bar" aria-hidden="true">
        {[1, 2, 3, 4, 5].map((n) => (
          <i key={n} data-on={n <= value} />
        ))}
      </span>
    </span>
  );
}

export function Plan({ proposal }: { proposal: Proposal }) {
  const { plan, review, repository, notes, request } = proposal;
  const excluded = Object.entries(plan.excluded);
  const link = (number: number) => (
    <a href={issueUrl(repository, number)} target="_blank" rel="noreferrer">
      #{number}
    </a>
  );
  const note = (text: string, numbers: number[]) =>
    numbers.length > 0 && (
      <p>
        {text}{" "}
        {numbers.map((number, index) => (
          <span key={number}>
            {index > 0 && ", "}
            {link(number)}
          </span>
        ))}
      </p>
    );
  const copies = (number: number, unsure: boolean) => {
    const group = proposal.analysis.duplicate_groups.find((g) => g.primary === number);
    return group?.duplicates.filter((n) => group.unsure.includes(n) === unsure) ?? [];
  };
  return (
    <section className="plan" aria-labelledby="plan-title">
      <h2 id="plan-title">
        {plan.items.length ? `Plan with ${plural(plan.items.length, "issue")}` : "No issue fits this sprint"}
      </h2>
      {request.constraints.length > 0 && <p className="hint">Limits you set: {request.constraints.join("; ")}</p>}
      {notes.map((note) => (
        <p className="hint" key={note}>
          {note}
        </p>
      ))}
      <ol className="plan-items">
        {plan.items.map((item) => (
          <li key={item.issue_number}>
            <span className="rank" aria-hidden="true">
              {item.rank}
            </span>
            <div className="plan-text">
              <h3>
                {link(item.issue_number)} {item.title}
              </h3>
              <p>{item.reason}</p>
              {note("Also reported as", copies(item.issue_number, false))}
              {note("Maybe also reported as", copies(item.issue_number, true))}
              {note("Already has a pull request:", item.related_prs)}
            </div>
            <div className="plan-numbers">
              <span className="category" data-category={item.category}>
                {item.category}
              </span>
              <Meter label="Severity" value={item.severity} />
              <Meter label="Effort" value={item.effort} />
            </div>
          </li>
        ))}
      </ol>

      {review.passed ? (
        <p className="review">The Review Agent found no problems.</p>
      ) : (
        <div className="review" data-problems>
          <p>The Review Agent still sees {plural(review.problems.length, "problem")}:</p>
          <ul>
            {review.problems.map((problem) => (
              <li key={problem}>{problem}</li>
            ))}
          </ul>
        </div>
      )}

      {excluded.length > 0 && (
        <details>
          <summary>{plural(excluded.length, "issue")} left out</summary>
          <ul className="excluded">
            {excluded.map(([number, reason]) => (
              <li key={number}>
                <span>
                  {link(Number(number))} {proposal.issue_titles[number]}
                </span>
                <div>
                  <p>{reason}</p>
                  {note("Already has a pull request:", proposal.analysis.related_prs[number] ?? [])}
                </div>
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}
