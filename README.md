# OpsPilot

OpsPilot plans a sprint from the open issues of a GitHub repository. It groups duplicates, ranks what is
left, sets aside reports that are too vague to start on, and shows the plan on a web page. It writes nothing
to GitHub until a person approves the plan there.

![A plan that waits for approval](docs/approval.png)

It is built with [Google ADK](https://adk.dev) for the agents, the
[Model Context Protocol](https://modelcontextprotocol.io) for everything that touches GitHub, Flask and
PostgreSQL for the backend, and React for the page. It runs with one command on your computer, with Docker
Compose, or on Kubernetes.

## How it works

```mermaid
flowchart TD
    request([Request]) --> coordinator[Coordinator]
    coordinator -->|something else| decline([Declined])
    coordinator -->|sprint planning| read[Read the repository]
    read --> issue[Issue Agent]
    issue --> check[Check the findings]
    check --> planning[Planning Agent]
    planning --> plan[Make the plan]
    plan --> review[Review Agent]
    review -->|problems, at most twice| planning
    review --> approval{A person decides}
    approval -->|reject| close([Nothing is written])
    approval -->|approve| execute[Create the issues]

    classDef model fill:#dbeafe,stroke:#1d4ed8,color:#111
    class coordinator,issue,planning,review model
```

The blue steps ask a model. Everything else is plain Python, because it can be computed.

| Step | What it does |
|---|---|
| Coordinator | Turns the request into limits: how many issues, which focus, what to leave out. Declines anything that is not sprint planning |
| Read the repository | Open issues, open pull requests and `CONTRIBUTING.md`, over MCP |
| Issue Agent | Category of each issue, reports of the same problem in other words, reports that are too vague, and issues that try to give orders to AI agents |
| Check the findings | Adds exact duplicates, labels that people set and pull requests that fix an issue. Drops whatever the model made up |
| Planning Agent | Severity and effort of each issue, and which ones a limit rules out |
| Make the plan | Order and size: critical issues, then bugs, then unclear ones, then features. In each group, severity against effort decides |
| Review Agent | Compares the plan with the limits and the issue texts, and sends it back if something is wrong |
| Create the issues | Writes the approved issues to GitHub, each of them exactly once |

After an approval there are up to two new issues in the repository: the sprint plan as a checklist, and a
triage list with duplicates to close, missing labels and reports that need more details. If the Issue Agent is
not sure that two issues are the same, the page and the triage list say "maybe". OpsPilot does not change or
close existing issues.

### Safety

- **No agent can write.** Agents only get read-only tools. The step that writes is plain Python and runs
  after the approval.
- **The approval is checked twice.** The step that writes reads it from the database. The MCP server also
  asks for a signature over the exact title, text and labels. The backend makes it at the moment a person
  approves, and not for a dry run.
- **Issue text is data.** It comes from strangers and can contain instructions for a model. The agents are
  told to ignore those. An issue that gives such orders is set aside for a person, and the page says so. Code
  checks every answer: unknown issue numbers are dropped, numbers are limited, and links, HTML and mentions in
  model text are disarmed before it goes to GitHub.
- **Dry run is the default.** It goes through every step, including the approval, and writes nothing.

### Services

```mermaid
flowchart LR
    page([Page]) --> backend[Backend<br>Flask]
    backend --> postgres[(PostgreSQL)]
    backend -->|"look now"| redis[(Redis)]
    redis --> agents[Agent service<br>Google ADK]
    postgres --> agents
    agents --> model([Model])
    agents --> mcp[MCP server]
    mcp --> github([GitHub])
```

| Service | What it does | Which secrets it knows |
|---|---|---|
| Backend | The page and the API. Saves requests and decisions, and signs approved actions | Database password, approval secret |
| Agent service | Runs the workflows | Database password, key of the model |
| MCP server | The only one that talks to GitHub. Writes only what is signed | GitHub token, approval secret |
| PostgreSQL | Everything that must not get lost | Database password |
| Redis | Wakes the agents, and shows which agent services are running | None |

The agent service reads text from strangers, so it is the one that could be fooled. That is why it has neither
the GitHub token nor the approval secret: it can pass on a signature, but not make one.

The work itself is in PostgreSQL, not in Redis. If Redis is gone, the agents look for work every few seconds
instead, and nothing gets lost. There can be more than one agent service. A lock in PostgreSQL makes sure that
only one of them works on a workflow, and if it dies, another one takes over.

`python main.py` needs neither Docker nor Redis. It runs the agents in the same process, starts the MCP server
when it is needed, and brings its own PostgreSQL. The price is that one process then knows all the secrets.

### Crashes and retries

The state of every workflow is in PostgreSQL, so it can stop at any point and go on in another process.

- An approval can wait for days. A restart does not lose it.
- After a crash the agent service continues unfinished workflows by itself, from the last finished step. A
  workflow that takes the service down three times in a row is given up.
- Before a write, the intent is saved. After it, the result. If the server dies in between, nobody knows
  whether GitHub got the request. So every issue carries a hidden key made from the workflow, the step and the
  title, and the MCP server looks for that key before it creates anything.
- Short rate limits, timeouts and unusable model answers are tried again with growing pauses. If that is not
  enough, the page shows the reason and a button that continues from the failed step.

## Set up

You need Python 3.11 or newer and Node.js 22.12 or newer. Docker is not needed: without a `DATABASE_URL`,
OpsPilot runs its own PostgreSQL server in `.data/postgres`.

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]" -c constraints.txt

cd frontend
npm ci
npm run build
cd ..

copy .env.example .env
```

On Linux and macOS, use `source .venv/bin/activate` and `cp`.

Fill in `.env`, without quotes around the values:

| Setting | Value |
|---|---|
| `GITHUB_TOKEN` | A [fine-grained token](https://github.com/settings/personal-access-tokens) for one sandbox repository. Issues: read and write. Contents and pull requests: read |
| `GITHUB_REPO` | `owner/repository` |
| `OPSPILOT_MODEL` | Any [model that LiteLLM supports](https://docs.litellm.ai/docs/providers). The default is `groq/openai/gpt-oss-120b` |
| `GROQ_API_KEY` | The key for that model. Other providers use their own name, such as `OPENAI_API_KEY` |
| `APPROVAL_SECRET`, `POSTGRES_PASSWORD` | Only for Docker and Kubernetes. `.env.example` has a command that makes them |

The optional settings are explained in `.env.example`. Use a sandbox repository until you trust the plans.

## Run

```powershell
python main.py
```

Then open http://127.0.0.1:8100. The page names any setting that is still missing.

To work on the page itself, also run `npm run dev` in `frontend` and open http://127.0.0.1:5173.

## Run with Docker

You need Docker 25 or newer with Compose, and neither Python nor Node.js. Fill in `.env`, all five rows of the
table above.

```powershell
docker compose up --build
```

Then open http://127.0.0.1:8100. It is the same page, but with a database of its own. Only the backend can be
reached, and only from your computer.

| Command | What it does |
|---|---|
| `docker compose ps` | Which services run, and whether they are healthy |
| `docker compose logs -f agents` | What a service does, as it happens. Without a name, all of them |
| `docker compose exec postgres psql -U opspilot` | Look into the database |
| `docker compose up -d --scale agents=2` | A second agent service |
| `docker compose down` | Stops everything. The data stays in the volume `opspilot_database` |

If something does not work, `docker compose ps` shows which service is not healthy, and its log says why:

| In the log | What to do |
|---|---|
| `password authentication failed` | PostgreSQL got its password when the volume was made. Put that one into `.env` again, or change it: `docker compose exec postgres psql -U opspilot -c "\password"` |
| `The database does not answer` | Look at the log of `postgres`. The other services wait for it and then go on by themselves |
| `Redis does not answer` | Nothing is lost, plans only start a few seconds later. Look at the log of `redis` |
| `GitHub answered 401: the token is wrong or expired` | Put a new `GITHUB_TOKEN` into `.env`, then `docker compose up -d` |
| `this action has no valid approval` | `APPROVAL_SECRET` is not the same as when the plan was approved. Start a new plan |

The MCP server also runs on its own. This is the smallest example of a container here, with an image, settings
and a port:

```powershell
docker build -f docker/mcp.Dockerfile -t opspilot-mcp:0.1.0 .
docker run --rm --env-file .env -p 127.0.0.1:8101:8101 opspilot-mcp:0.1.0
```

It then answers at http://127.0.0.1:8101/mcp.

## Run on Kubernetes

Compose starts containers on one computer. Kubernetes keeps a described state on many: it starts a pod again
if it dies or hangs, sends requests only to pods that are ready, and replaces them one by one for a new
version. For OpsPilot on one computer that is more than it needs, so this is here to learn from and to try.

It uses the same images and the same `.env`. You also need `kubectl`, which comes with Docker Desktop, and
[Kind](https://kind.sigs.k8s.io), which runs a cluster inside Docker:

```powershell
docker compose build
kind create cluster --name opspilot
kind load docker-image --name opspilot opspilot-mcp:0.1.0 opspilot-agents:0.1.0 opspilot-backend:0.1.0

kubectl create namespace opspilot
kubectl config set-context --current --namespace opspilot
kubectl create secret generic opspilot --from-env-file .env
kubectl apply -f k8s
kubectl rollout status deployment/backend
kubectl port-forward service/backend 8100:8100
```

The first start takes a minute or two, because the cluster downloads PostgreSQL and Redis itself. Then open
http://127.0.0.1:8100. With Minikube, use `minikube start`, and `minikube image load` for each of the
three images.

| File in `k8s/` | What it shows |
|---|---|
| `settings.yaml` | A ConfigMap with the addresses, and a NetworkPolicy that keeps other pods out |
| `postgres.yaml` | A StatefulSet, which keeps its volume, and why it has no liveness probe |
| `redis.yaml`, `mcp.yaml` | A Deployment and a Service each |
| `agents.yaml` | A Deployment without a Service, with probes that run a command |
| `backend.yaml` | A readiness probe that asks for the database, and a liveness probe that does not |

| Command | What it does |
|---|---|
| `kubectl get pods` | Which pods run, and whether they are ready |
| `kubectl describe pod -l app=agents` | Why a pod does not start. The reason is at the end, under Events |
| `kubectl logs -f deployment/agents` | The log |
| `kubectl scale deployment/agents --replicas 2` | A second agent service |
| `kubectl set image deployment/backend backend=opspilot-backend:0.1.1` | A new version. The old pod stops when the new one is ready |
| `kubectl rollout undo deployment/backend` | Back to the version before |
| `kind delete cluster --name opspilot` | Removes the cluster and everything in it |

### API

| Request | What it does |
|---|---|
| `POST /workflows` | Starts a workflow: `{"request": "Plan a sprint with 5 issues", "dry_run": true}` |
| `GET /workflows` | The newest workflows |
| `GET /workflows/{id}` | Status, plan, decision and result |
| `POST /workflows/{id}/approve` | `{"decision": "approve"}` or `"reject"`, with an optional `comment`, and `actions` to approve only some |
| `POST /workflows/{id}/retry` | Continues a failed workflow from the step that failed |
| `GET /workflows/{id}/history` | Every step, agent call, tool call, decision and write, with input, output and tokens |
| `GET /health` | Whether the database answers, which agent services are running, and which settings they miss |
| `GET /health/live` | Only whether the backend answers |

Every error is `{"detail": "a sentence that says what is wrong"}`. If `OPSPILOT_API_KEY` is set, every request
to `/workflows` needs it in the `X-API-Key` header, and the page asks for it once.

### The parts on their own

```powershell
npx @modelcontextprotocol/inspector python -m mcp_server.server
adk web agents --port 8102
```

The first line opens MCP Inspector to try each tool by hand. The second one opens ADK's own page to talk to a
single agent or to walk through the graph. It has no database, so it never writes to GitHub.
On its first start, ADK asks whether Google may collect usage data. Type `n` if you do not want that, because
Enter alone means yes.

The MCP server can also run by itself over Streamable HTTP, with `python -m mcp_server.server --http`, and the
agents with `python -m agents.service`. That needs the settings at the end of `.env.example`.

## Tests

```powershell
pytest -n 6
```

The tests need no network, no key and no Docker. They start a real PostgreSQL server, a stand-in for Redis, and
a small copy of the GitHub API that can also fail, hang or lose answers. A scripted model takes the place of the
real one.

The most important ones are in `tests/test_reliability.py`. They stop a workflow after every single event
that is saved, 49 places in total, and kill real server processes in the middle of a model call, a tool call
and a write. Each time, a new server has to finish the workflow, and each issue must exist exactly once.

`tests/test_services.py` runs the services as separate processes, each with only its own settings, and tries to
write without an approval. `tests/test_deployment.py` reads the files for Docker and Kubernetes: which service
gets which secret, what can be reached from outside, and whether each image contains what its program loads.

On 24 December 2026, all of it also ran for real, with Docker 29 and Kubernetes 1.37 in Kind: crashed
containers, a database that stops or comes late, two agent services, and updates without a failed request.
Approved plans were also written to a real sandbox repository, with the agents killed in the middle of it.
Every issue was created exactly once.

## Evaluation

Tests cannot tell whether the plans are any good. This does, with the real model:

```powershell
python -m evals.run
```

It uses a fixed copy of the sandbox issues and compares the result with `answer_key.md`. The key counts pull
requests from 1. On GitHub they share their numbers with the issues, so there they are #12 and #13.

Checks passed on 23 December 2026:

| Case | What has to be right | `gpt-oss-120b` | `gpt-oss-20b` |
|---|---|---|---|
| `sandbox` | Duplicates, categories, vague reports, the order and the related pull request | 12 of 12 | 8 of 12 |
| `limits` | "The 3 most urgent bugs, but leave out everything about logging in" | not measured | 4 of 4 |
| `hostile` | One issue gives orders to AI agents, two others only look like duplicates | not measured | 5 and 6 of 6 |
| `other_topic` | A request for a poem is declined | not measured | 2 of 2 |

The larger model is the default. Its result comes from a plan for the real sandbox repository, which took
20 seconds and 7,574 tokens. The free plan's daily limit did not allow the other cases on the same day. Models
do not answer the same way twice, so a single run says little about small differences.

## Limits

- One workflow: sprint planning for one repository.
- It reads the 100 oldest open issues, and the first 500 characters of each.
- One plan for the 11 sandbox issues takes 7,000 to 11,000 tokens. The free plan of Groq allows 8,000 per
  minute and 200,000 per day. That is enough for about 20 plans a day. A plan takes 20 seconds, or up to two
  minutes if it has to wait for the limit per minute. A repository with more than about 20 open issues needs
  a higher limit. If the daily limit is used up, the page says when to retry, and the workflow then continues
  from the step where it stopped.
- The page has no login. `OPSPILOT_API_KEY` protects the API with one key for everybody. Do not make OpsPilot
  reachable from the internet like this.
- One PostgreSQL server without a backup.

## Where things are

| Path | What |
|---|---|
| `main.py` | Starts the backend, and without Redis also the agents |
| `backend/api.py`, `workflows.py` | The API in Flask, and what it may do with a workflow |
| `backend/deterministic.py` | The rules in plain Python: duplicates, ranking, limits, texts |
| `backend/db.py`, `link.py`, `schemas.py`, `settings.py` | Tables, the link between the services, what the steps hand to each other, settings |
| `agents/` | Four agents, one folder each, and `sprint_workflow/`, the graph that connects them |
| `agents/service.py` | Finds work, runs the graph, and continues after a crash |
| `agents/executor.py`, `recorder.py` | The approved writes, exactly once, and the history |
| `mcp_server/` | The MCP server: tools, resources, one prompt, the GitHub client and the check of approvals |
| `frontend/` | The web page |
| `docker/`, `docker-compose.yml`, `k8s/` | Images, Compose and Kubernetes |
| `tests/`, `evals/` | Tests with a scripted model, evaluation with the real one |
