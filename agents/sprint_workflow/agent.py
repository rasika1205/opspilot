"""The sprint planning workflow as an ADK graph.

    START -> coordinator -+-> read_repository -> issue_agent -> check_findings -> planning_agent
                          |                                                        |        ^
                          +-> decline                                        make_plan      | problems found,
                                                                                   v        | at most twice
                                              request_approval <- check_review <- review_agent
                                                     |                  +-------------------+
                                       (waits for a person, state in PostgreSQL)
                                                     |
                                       route_decision -+-> execute
                                                       +-> close

Agents judge, plain functions do the rest. The graph can stop at any point and go on in
another process: ADK saves every finished step in the session.
"""

import asyncio
import functools
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, Protocol

from google.adk import Workflow
from google.adk.agents.context import Context
from google.adk.events import Event, RequestInput
from google.adk.models import BaseLlm
from google.adk.workflow import DEFAULT_ROUTE, RetryConfig, node

from agents.coordinator.agent import create as create_coordinator
from agents.issue_agent.agent import create as create_issue_agent
from agents.mcp_client import GitHubMcp, with_github
from agents.planning_agent.agent import create as create_planning_agent
from agents.review_agent.agent import create as create_review_agent
from backend import deterministic as rules
from backend.schemas import (
    ActionResult,
    ApprovalDecision,
    Estimates,
    Issue,
    IssueAnalysis,
    IssueFindings,
    Proposal,
    PullRequest,
    Repository,
    ReviewResult,
    SprintPlan,
    SprintRequest,
)

APPROVAL_ID = "approval"
MAX_ISSUES = 100
MAX_REVISIONS = 2

# A model call can hit a rate limit, time out, or answer with something that is not
# valid JSON. Those are worth another try. A wrong API key is not, so it is not listed.
MODEL_RETRY = RetryConfig(
    max_attempts=7,  # waits up to 90 seconds in total: rate limits often count per minute
    initial_delay=2,
    max_delay=30,
    exceptions=[
        "APIConnectionError",
        "BadRequestError",
        "EmptyAnswer",
        "InternalServerError",
        "JSONDecodeError",
        "NodeTimeoutError",
        "RateLimitError",
        "ServiceUnavailableError",
        "Timeout",
        "ValidationError",
    ],
)
MODEL_TIMEOUT = 300  # for one agent with all its calls


class Services(Protocol):
    """What the graph needs from the application around it."""

    async def past_comments(self) -> list[str]:
        """What people said about earlier plans."""

    async def execute(self, workflow_id: str) -> list[ActionResult]:
        """Run the approved actions. Must check the approval itself and be safe to repeat."""

    def record(self, workflow_id: str, name: str, given: Any) -> Any:
        """An async context manager that logs one step. Its value has an `output` to set."""


class NoServices:
    """Used by `adk web`, where there is no database: nothing is saved and nothing is written."""

    async def past_comments(self) -> list[str]:
        return []

    async def execute(self, workflow_id: str) -> list[ActionResult]:
        return []

    @asynccontextmanager
    async def record(self, workflow_id: str, name: str, given: Any) -> AsyncIterator[Any]:
        yield type("Step", (), {"output": None})()


def _compact(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


async def _read(github: GitHubMcp) -> Repository:
    """The four reads do not need each other, so they run at the same time."""
    issues, pulls, guidelines, metadata = await asyncio.gather(
        github.call("list_open_issues", limit=MAX_ISSUES),
        github.call("list_open_pull_requests", limit=MAX_ISSUES),
        github.read("repo://contributing"),
        github.read("repo://metadata"),
    )
    notes = []
    if len(issues) == MAX_ISSUES:
        notes.append(f"Only the {MAX_ISSUES} oldest open issues were read. There may be more.")
    return Repository(
        name=json.loads(metadata)["name"],
        guidelines=guidelines[:4000],
        issues=[Issue(**i) for i in issues],
        pull_requests=[PullRequest(**p) for p in pulls],
        notes=notes,
    )


def build_workflow(services: Services, model: BaseLlm | None = None) -> Workflow:
    def step(function: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        """Log a plain-Python step the same way agent and tool calls are logged."""

        @functools.wraps(function)
        async def logged(node_input: Any, ctx: Context) -> Any:
            async with services.record(ctx.session.id, function.__name__, node_input) as entry:
                result = await function(node_input, ctx)
                entry.output = result.output if isinstance(result, Event) else result
                return result

        return logged

    def agent(created: Any) -> Any:
        return node(created, retry_config=MODEL_RETRY, timeout=MODEL_TIMEOUT)

    def planning_input(ctx: Context, problems: list[str]) -> str:
        repository = Repository(**ctx.state["repository"])
        request = SprintRequest(**ctx.state["request"])
        analysis = IssueAnalysis(**ctx.state["analysis"])
        numbers, _ = rules.candidates(repository.issues, analysis, request)
        return _compact(
            {
                "constraints": request.constraints,
                "comments_on_earlier_plans": ctx.state["past_comments"],
                "problems_to_fix": problems,
                "candidates": [
                    {
                        "issue_number": i.number,
                        "title": i.title,
                        "category": analysis.category[i.number],
                        "body": i.body,
                    }
                    for i in repository.issues
                    if i.number in numbers
                ],
            }
        )

    # ---- steps -----------------------------------------------------------------

    @step
    async def route_request(node_input: SprintRequest, ctx: Context) -> Event:
        request = rules.clean_request(node_input)
        ctx.state["request"] = request.model_dump()
        return Event(output=request.model_dump(), route=request.intent)

    @step
    async def decline(node_input: dict, ctx: Context) -> str:
        message = node_input.get("note") or "OpsPilot can only plan sprints."
        ctx.state["outcome"] = {"status": "completed", "message": message, "actions": []}
        return message

    @step
    async def read_repository(node_input: dict, ctx: Context) -> str:
        repository = await with_github(_read)
        ctx.state["repository"] = repository.model_dump()
        ctx.state["past_comments"] = await services.past_comments()
        copies = {n for g in rules.find_exact_duplicates(repository.issues) for n in g.duplicates}
        return _compact(
            {
                "guidelines": repository.guidelines,
                "comments_on_earlier_plans": ctx.state["past_comments"],
                "issues": [
                    {"issue_number": i.number, "title": i.title, "labels": i.labels, "body": i.body}
                    for i in repository.issues
                    if i.number not in copies and not i.created_by_opspilot
                ],
            }
        )

    @step
    async def check_findings(node_input: IssueFindings, ctx: Context) -> str:
        repository = Repository(**ctx.state["repository"])
        analysis = rules.analyse(repository.issues, repository.pull_requests, node_input)
        ctx.state["analysis"] = analysis.model_dump(mode="json")
        return planning_input(ctx, problems=[])

    @step
    async def make_plan(node_input: Estimates, ctx: Context) -> str:
        repository = Repository(**ctx.state["repository"])
        request = SprintRequest(**ctx.state["request"])
        analysis = IssueAnalysis(**ctx.state["analysis"])
        plan = rules.build_plan(repository.issues, analysis, request, node_input)
        ctx.state["plan"] = plan.model_dump(mode="json")
        left_out = {
            e.issue_number: e.leave_out
            for e in node_input.estimates
            if e.leave_out and plan.excluded.get(e.issue_number) == e.leave_out
        }
        planned = {i.issue_number for i in plan.items}
        return _compact(
            {
                "constraints": request.constraints,
                "plan": [i.model_dump(exclude={"title"}) for i in plan.items],
                "left_out_for_a_constraint": left_out,
                "issues": [
                    {"issue_number": i.number, "title": i.title, "body": i.body}
                    for i in repository.issues
                    if i.number in planned | left_out.keys()
                ],
            }
        )

    @step
    async def check_review(node_input: ReviewResult, ctx: Context) -> Event:
        review = ReviewResult(passed=not node_input.problems, problems=node_input.problems)
        revisions = ctx.state.get("revisions", 0)
        if not review.passed and revisions < MAX_REVISIONS:
            ctx.state["revisions"] = revisions + 1
            return Event(output=planning_input(ctx, review.problems), route="revise")

        repository = Repository(**ctx.state["repository"])
        analysis = IssueAnalysis(**ctx.state["analysis"])
        plan = SprintPlan(**ctx.state["plan"])
        actions = rules.propose_actions(ctx.session.id, repository.issues, analysis, plan)
        proposal = Proposal(
            request=SprintRequest(**ctx.state["request"]),
            repository=repository.name,
            issue_titles={i.number: i.title for i in repository.issues},
            analysis=analysis,
            plan=plan,
            review=review,
            actions=actions,
            notes=repository.notes + [f"#{n} is set aside: {rules.SUSPICIOUS}." for n in analysis.suspicious],
        ).model_dump(mode="json")
        if not actions:
            message = "There is nothing to plan: no open issue fits this request."
            ctx.state["outcome"] = {"status": "completed", "message": message, "actions": []}
            return Event(output=message, route="nothing_to_do")
        ctx.state["proposal"] = proposal
        return Event(output="ready", route="ready")

    def request_approval(node_input: Any):
        yield RequestInput(
            interrupt_id=APPROVAL_ID,
            message="Review the plan. Nothing is written to GitHub before you approve.",
            response_schema=ApprovalDecision,
        )

    @step
    async def route_decision(node_input: ApprovalDecision, ctx: Context) -> Event:
        return Event(output=node_input.model_dump(), route=node_input.decision)

    @step
    async def execute(node_input: dict, ctx: Context) -> list[dict]:
        results = [r.model_dump() for r in await services.execute(ctx.session.id)]
        ctx.state["outcome"] = {"status": "completed", "message": "", "actions": results}
        return results

    @step
    async def close(node_input: dict, ctx: Context) -> str:
        ctx.state["outcome"] = {"status": "rejected", "message": node_input.get("comment", ""), "actions": []}
        return "Rejected. Nothing was written to GitHub."

    def finish(node_input: Any) -> None:
        return None

    # ---- graph -------------------------------------------------------------------

    planner = agent(create_planning_agent(model))
    return Workflow(
        name="sprint_workflow",
        edges=[
            ("START", agent(create_coordinator(model)), route_request),
            (route_request, {"sprint_planning": read_repository, DEFAULT_ROUTE: decline}),
            (read_repository, agent(create_issue_agent(model)), check_findings, planner),
            (planner, make_plan, agent(create_review_agent(model)), check_review),
            (check_review, {"revise": planner, "ready": request_approval, "nothing_to_do": finish}),
            (request_approval, route_decision),
            (route_decision, {"approve": execute, "reject": close}),
        ],
    )


root_agent = build_workflow(NoServices())
