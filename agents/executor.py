"""Runs the approved writes, each of them exactly once.

For every action there are three moments:

    1. save "intent" in executed_actions
    2. create the issue on GitHub
    3. save the result

A crash between 1 and 3 leaves an "intent" row, and nobody knows whether GitHub got
the request. That is safe: the action's key is hidden in the issue text, and
create_github_issue looks for that key before it creates anything.
"""

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agents.mcp_client import GitHubMcp, ToolFailed, with_github
from backend.db import Approval, ExecutedAction, Workflow
from backend.schemas import ActionResult, Proposal, ProposedAction

Sessions = async_sessionmaker[AsyncSession]


class NotApproved(Exception):
    pass


class ActionsFailed(Exception):
    pass


async def execute_approved(sessions: Sessions, workflow_id: str) -> list[ActionResult]:
    """The approval gate. It trusts only what is saved in the database, not what the graph passes on."""
    async with sessions() as db:
        workflow = await db.get(Workflow, workflow_id)
        approval = await db.get(Approval, workflow_id)
    if workflow is None or workflow.proposal is None or approval is None or approval.decision != "approve":
        raise NotApproved("Nobody approved this plan, so nothing was written to GitHub.")
    actions = [
        action
        for action in Proposal(**workflow.proposal).actions
        if approval.actions is None or action.key in approval.actions
    ]

    async def run_all(github: GitHubMcp) -> list[ActionResult]:
        return [await _run_once(sessions, github, workflow, approval, action) for action in actions]

    results = await with_github(run_all)
    if failed := [r for r in results if r.status == "failed"]:
        raise ActionsFailed(" ".join(f"“{r.title}” was not created: {r.error}" for r in failed))
    return results


async def _run_once(
    sessions: Sessions, github: GitHubMcp, workflow: Workflow, approval: Approval, action: ProposedAction
) -> ActionResult:
    async with sessions.begin() as db:
        await db.execute(
            insert(ExecutedAction)
            .values(key=action.key, workflow_id=workflow.id, step=action.step, title=action.title)
            .on_conflict_do_nothing()
        )
        row = await db.get_one(ExecutedAction, action.key)
        if row.status in ("done", "dry_run"):
            return _result(row)

    try:
        answer = await github.call(
            "create_github_issue",
            title=action.title,
            body=action.body,
            labels=action.labels,
            idempotency_key=action.key,
            dry_run=workflow.dry_run,
            # The backend made it when a person approved this. It cannot be made here.
            approval_signature=(approval.signatures or {}).get(action.key, ""),
        )
    except ToolFailed as error:
        outcome = {"status": "failed", "error": str(error)}
    else:
        outcome = {
            "status": "dry_run" if answer["dry_run"] else "done",
            "issue_number": answer.get("number"),
            "issue_url": answer.get("url"),
            "recovered": not answer["dry_run"] and not answer["created"],
            "error": None,
        }

    async with sessions.begin() as db:
        await db.execute(
            update(ExecutedAction)
            .where(ExecutedAction.key == action.key)
            .values(**outcome, finished_at=func.now())
        )
    async with sessions() as db:
        return _result((await db.scalars(select(ExecutedAction).filter_by(key=action.key))).one())


def _result(row: ExecutedAction) -> ActionResult:
    return ActionResult(
        key=row.key,
        title=row.title,
        status=row.status,
        issue_number=row.issue_number,
        issue_url=row.issue_url,
        recovered=row.recovered,
        error=row.error,
    )
