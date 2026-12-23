import { getHealth, getWorkflows } from "./api";
import { ApiKeyForm } from "./components/ApiKeyForm";
import { RequestForm } from "./components/RequestForm";
import { WorkflowList } from "./components/WorkflowList";
import { WorkflowView } from "./components/WorkflowView";
import { isActive } from "./format";
import { select, usePolling, useSelected } from "./hooks";

export function App() {
  const selected = useSelected();
  const health = usePolling("health", getHealth, (data) => (data?.agents?.length ? 15_000 : 3000));
  const list = usePolling("list", getWorkflows, (data) =>
    data?.some((workflow) => isActive(workflow.status)) ? 2000 : 6000,
  );

  if (list.error?.status === 401)
    return (
      <ApiKeyForm
        onSaved={() => {
          list.refresh();
          health.refresh();
        }}
      />
    );

  const agents = health.data?.agents;
  const missing = [...new Set(agents?.flatMap((agent) => agent.missing_settings))];
  return (
    <div className="shell" data-view={selected ? "workflow" : "home"}>
      <header className="top">
        <a className="brand" href="#/">
          <img src="/icon.svg" alt="" width="28" height="28" />
          OpsPilot
        </a>
        {health.data?.repository && (
          <a
            className="repository"
            href={`https://github.com/${health.data.repository}`}
            target="_blank"
            rel="noreferrer"
          >
            {health.data.repository}
          </a>
        )}
      </header>

      {missing.length > 0 && (
        <p className="banner" role="alert">
          Add {new Intl.ListFormat("en-GB").format(missing)} to <code>.env</code>, then restart OpsPilot. Until then,
          workflows will fail.
        </p>
      )}
      {agents?.length === 0 && !health.error && (
        <p className="banner" role="status">
          The agents are still starting, or not running. Plans wait for them.
        </p>
      )}
      {list.error && (
        <p className="banner" role="alert">
          {list.error.message}
        </p>
      )}

      <aside className="side">
        <RequestForm
          onStarted={(id) => {
            list.refresh();
            select(id);
          }}
        />
        <WorkflowList workflows={list.data} selected={selected} />
      </aside>

      <main className="main">
        {selected ? (
          <WorkflowView key={selected} id={selected} onChange={list.refresh} />
        ) : (
          <div className="empty">
            <h1>Plan a sprint from your open issues</h1>
            <p>
              Four agents read the repository, find duplicates, rank the work and check the plan. You decide what is
              written to GitHub.
            </p>
          </div>
        )}
      </main>
    </div>
  );
}
