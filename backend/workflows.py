"""What the API does with workflows: it reads and saves them, and leaves the work to the agent service.

A workflow with the status "running" or "executing" is work for that service. Everything here that
sets one of those also calls `wake`, so that it starts at once.
"""

import uuid

from sqlalchemy import Engine, select
from sqlalchemy.orm import sessionmaker

from backend.db import Approval, ExecutedAction, Workflow, WorkflowStep
from backend.link import Link
from backend.schemas import ApprovalDecision, Proposal
from mcp_server.approval import sign_action

History = tuple[list[WorkflowStep], Approval | None, list[ExecutedAction]]


class NotFound(Exception):
    pass


class Conflict(Exception):
    """The workflow is not in a state where this is possible."""


class Invalid(Exception):
    pass


class Workflows:
    def __init__(self, engine: Engine, link: Link):
        self.engine = engine
        self.link = link
        self._sessions = sessionmaker(engine, expire_on_commit=False)

    def create(self, request: str, dry_run: bool) -> Workflow:
        workflow = Workflow(id=str(uuid.uuid4()), request=request, dry_run=dry_run, status="running")
        with self._sessions.begin() as db:
            db.add(workflow)
        self.link.wake(workflow.id)
        return self.get(workflow.id)

    def get(self, workflow_id: str) -> Workflow:
        with self._sessions() as db:
            workflow = db.get(Workflow, workflow_id)
        if workflow is None:
            raise NotFound("There is no workflow with this id.")
        return workflow

    def approval(self, workflow_id: str) -> Approval | None:
        with self._sessions() as db:
            return db.get(Approval, workflow_id)

    def recent(self, limit: int) -> list[Workflow]:
        with self._sessions() as db:
            newest = select(Workflow).order_by(Workflow.created_at.desc(), Workflow.id).limit(limit)
            return [*db.scalars(newest)]

    def history(self, workflow_id: str) -> History:
        self.get(workflow_id)
        with self._sessions() as db:
            steps = db.scalars(
                select(WorkflowStep).filter_by(workflow_id=workflow_id).order_by(WorkflowStep.id)
            )
            actions = db.scalars(
                select(ExecutedAction).filter_by(workflow_id=workflow_id).order_by(ExecutedAction.created_at)
            )
            return [*steps], db.get(Approval, workflow_id), [*actions]

    def decide(self, workflow_id: str, decision: ApprovalDecision) -> Workflow:
        """Save a person's decision, then let the workflow go on.

        The decision and the new status are saved together, on a locked row. A second
        click, or a second browser, waits for the first and then finds nothing to decide.
        """
        approved = decision.decision == "approve"
        with self._sessions.begin() as db:
            workflow = db.get(Workflow, workflow_id, with_for_update=True)
            if workflow is None:
                raise NotFound("There is no workflow with this id.")
            if workflow.status != "awaiting_approval" or workflow.proposal is None:
                raise Conflict(f"This workflow is not waiting for approval. Its status is {workflow.status}.")
            chosen = Proposal(**workflow.proposal).actions
            if approved and decision.actions is not None:
                if not decision.actions or not set(decision.actions) <= {a.key for a in chosen}:
                    raise Invalid("Choose at least one of the proposed actions, or reject the plan.")
                chosen = [a for a in chosen if a.key in decision.actions]
            # The agent service talks to the model, so it does not know the secret behind these
            # signatures. It can only write what was signed here, exactly as the person saw it.
            may_write = approved and not workflow.dry_run
            db.add(
                Approval(
                    workflow_id=workflow_id,
                    decision=decision.decision,
                    comment=decision.comment.strip(),
                    actions=decision.actions if approved else None,
                    signatures={a.key: sign_action(a.key, a.title, a.body, a.labels) for a in chosen}
                    if may_write
                    else None,
                )
            )
            workflow.status = "executing" if approved else "running"
        self.link.wake(workflow_id)
        return self.get(workflow_id)

    def retry(self, workflow_id: str) -> Workflow:
        """Continue a failed workflow from the step that failed."""
        with self._sessions.begin() as db:
            workflow = db.get(Workflow, workflow_id, with_for_update=True)
            if workflow is None:
                raise NotFound("There is no workflow with this id.")
            if workflow.status != "failed":
                raise Conflict(f"Only a failed workflow can be retried. Its status is {workflow.status}.")
            approval = db.get(Approval, workflow_id)
            workflow.status = "executing" if approval and approval.decision == "approve" else "running"
            workflow.error, workflow.starts = None, 0
        self.link.wake(workflow_id)
        return self.get(workflow_id)
