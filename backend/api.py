"""The HTTP API and the web page, in Flask. Run it with `python main.py`."""

import hmac
import mimetypes
import os
from datetime import datetime
from typing import Annotated, Any, Literal, TypeVar

from flask import Blueprint, Flask, Response, abort, current_app, request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from pydantic_core import to_json
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from werkzeug.exceptions import HTTPException

from backend import db
from backend.schemas import ApprovalDecision, Proposal
from backend.settings import ROOT, first_line
from backend.workflows import Conflict, Invalid, NotFound, Workflows

FRONTEND = ROOT / "frontend" / "dist"
# On some Windows computers .js counts as plain text, and then no browser runs it.
mimetypes.add_type("text/javascript", ".js")

Data = TypeVar("Data", bound=BaseModel)


# ---- what goes in and out ------------------------------------------------------------


class NewWorkflow(BaseModel):
    request: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    dry_run: bool = True  # go through everything, but write nothing to GitHub


class Newest(BaseModel):
    limit: int = Field(default=50, ge=1, le=200)


class ApprovalOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    decision: Literal["approve", "reject"]
    comment: str
    actions: list[str] | None
    decided_at: datetime


class WorkflowSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    request: str
    status: str
    dry_run: bool
    created_at: datetime
    updated_at: datetime


class WorkflowOut(WorkflowSummary):
    proposal: Proposal | None
    result: dict[str, Any] | None
    error: str | None
    approval: ApprovalOut | None = None


class HistoryEntry(BaseModel):
    kind: Literal["step", "agent", "tool", "approval", "action"]
    name: str
    status: str
    started_at: datetime
    finished_at: datetime | None = None
    input: Any = None
    output: Any = None
    error: str | None = None
    tokens: int | None = None


def answer(data: Any, status: int = 200) -> Response:
    """Pydantic writes the JSON. Flask's own would sort the fields and write dates in another way."""
    return Response(to_json(data), status, mimetype="application/json")


def sent(shape: type[Data]) -> Data:
    """The checked body of this request. It has to be JSON, which other websites cannot send."""
    if not request.is_json:
        abort(415, "Send JSON, with the header Content-Type: application/json.")
    return shape.model_validate_json(request.get_data())


# ---- endpoints ---------------------------------------------------------------------------

api = Blueprint("workflows", __name__, url_prefix="/workflows")


def workflows() -> Workflows:
    return current_app.extensions["workflows"]


def key_fits() -> bool:
    """Always true unless OPSPILOT_API_KEY is set."""
    expected, given = os.getenv("OPSPILOT_API_KEY", ""), request.headers.get("X-API-Key", "")
    return not expected or hmac.compare_digest(given.encode(), expected.encode())


@api.before_request
def check_key() -> None:
    if not key_fits():
        abort(401, "This server needs an API key.")


def show(workflow: db.Workflow, status: int = 200) -> Response:
    approval = workflows().approval(workflow.id)
    shown = WorkflowOut.model_validate(workflow)
    shown.approval = ApprovalOut.model_validate(approval) if approval else None
    return answer(shown, status)


@api.post("")
def start_workflow() -> Response:
    """Start a workflow. It runs in the background: poll GET /workflows/{id} for its status."""
    new = sent(NewWorkflow)
    return show(workflows().create(new.request, new.dry_run), 202)


@api.get("")
def list_workflows() -> Response:
    asked = Newest.model_validate(request.args.to_dict())
    return answer([WorkflowSummary.model_validate(w) for w in workflows().recent(asked.limit)])


@api.get("/<workflow_id>")
def get_workflow(workflow_id: str) -> Response:
    return show(workflows().get(workflow_id))


@api.post("/<workflow_id>/approve")
def approve_workflow(workflow_id: str) -> Response:
    """Approve or reject the proposed plan. This is the only way to let a workflow write to GitHub."""
    return show(workflows().decide(workflow_id, sent(ApprovalDecision)), 202)


@api.post("/<workflow_id>/retry")
def retry_workflow(workflow_id: str) -> Response:
    """Continue a failed workflow from the step that failed."""
    return show(workflows().retry(workflow_id), 202)


@api.get("/<workflow_id>/history")
def get_history(workflow_id: str) -> Response:
    """Everything that happened, oldest first: steps, agent calls, tool calls, the decision, writes."""
    steps, approval, actions = workflows().history(workflow_id)
    entries = [
        HistoryEntry(
            kind=s.kind,
            name=s.name,
            status=s.status,
            started_at=s.started_at,
            finished_at=s.finished_at,
            input=s.input,
            output=s.output,
            error=s.error,
            tokens=s.tokens,
        )
        for s in steps
    ]
    if approval:
        entries.append(
            HistoryEntry(
                kind="approval",
                name=approval.decision,
                status="completed",
                started_at=approval.decided_at,
                finished_at=approval.decided_at,
                output={"comment": approval.comment, "actions": approval.actions},
            )
        )
    entries += [
        HistoryEntry(
            kind="action",
            name=a.title,
            status=a.status,
            started_at=a.created_at,
            finished_at=a.finished_at,
            input={"idempotency_key": a.key},
            output={"issue_number": a.issue_number, "issue_url": a.issue_url, "recovered": a.recovered},
            error=a.error,
        )
        for a in actions
    ]
    return answer(sorted(entries, key=lambda e: e.started_at))


# ---- errors: always {"detail": "one sentence for a person"} ------------------------------------


def refused(error: HTTPException) -> Response:
    response = Response(headers=error.get_headers())
    response.status_code = error.code or 500
    response.data, response.mimetype = to_json({"detail": error.description}), "application/json"
    return response


def not_valid(error: ValidationError) -> Response:
    problems = [f"{'.'.join(map(str, e['loc'])) or 'body'}: {e['msg']}" for e in error.errors()]
    return answer({"detail": "; ".join(problems)}, 422)


def no_database(error: OperationalError) -> Response:
    current_app.logger.warning("The database does not answer (%s).", first_line(error))
    return answer({"detail": "The database does not answer. Try again in a moment."}, 503)


# ---- the app ---------------------------------------------------------------------------------


def create_app(using: Workflows) -> Flask:
    app = Flask("opspilot", static_folder=FRONTEND, static_url_path="")
    app.extensions["workflows"] = using
    # Another website cannot reach this API through a name that points to this computer.
    app.config["TRUSTED_HOSTS"] = os.getenv("OPSPILOT_ALLOWED_HOSTS", "127.0.0.1,localhost").split(",")
    app.config["MAX_CONTENT_LENGTH"] = 100_000  # bytes; a request and a comment have 2,000 characters
    app.register_blueprint(api)

    app.register_error_handler(HTTPException, refused)
    app.register_error_handler(ValidationError, not_valid)
    app.register_error_handler(OperationalError, no_database)
    app.register_error_handler(NotFound, lambda error: answer({"detail": str(error)}, 404))
    app.register_error_handler(Conflict, lambda error: answer({"detail": str(error)}, 409))
    app.register_error_handler(Invalid, lambda error: answer({"detail": str(error)}, 422))

    @app.after_request
    def protect(response: Response) -> Response:
        # Nobody can put this page into a frame of another website and trick a person into approving.
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/")
    def page() -> Response:
        if not (FRONTEND / "index.html").exists():
            abort(404, "The page is not built yet. Run `npm ci` and `npm run build` in the folder frontend.")
        return app.send_static_file("index.html")

    @app.get("/health")
    def health() -> Response:
        """Can this server do its work? Also tells the page about the repository and the agent services."""
        with using.engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        if not key_fits():
            return answer({"status": "ok"})  # enough for a monitor
        repository = os.getenv("GITHUB_REPO", "")
        return answer({"status": "ok", "repository": repository, "agents": using.link.agents()})

    @app.get("/health/live")
    def live() -> Response:
        """Does this server still answer? A database that is gone is no reason to restart it."""
        return answer({"status": "ok"})

    return app
