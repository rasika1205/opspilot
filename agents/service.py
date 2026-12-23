"""The agent service: finds workflows that have to move on, and runs the agents for them.

    python -m agents.service

That is how it runs in a container of its own, with REDIS_URL set. Without Redis, `python main.py`
runs it in a thread.

There is one way to move a workflow forward: `_drive`. It looks at what is saved and continues
from there. Starting, approving, retrying after a failure and recovering after a crash all end up
in it, so there is only one path to get right.
"""

import asyncio
import logging
import os
import signal
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

from google.adk.apps import App, ResumabilityConfig
from google.adk.events import Event
from google.adk.models import BaseLlm
from google.adk.runners import Runner
from google.adk.sessions import Session
from google.adk.sessions.database_session_service import DatabaseSessionService
from google.genai import types
from sqlalchemy import URL, NullPool, func, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, async_sessionmaker, create_async_engine

from agents import alive
from agents.common import ModelLimit, missing_settings, model_name
from agents.executor import ActionsFailed, NotApproved, execute_approved
from agents.mcp_client import McpUnavailable, ToolFailed
from agents.recorder import CallLogger, Recorder
from agents.sprint_workflow.agent import APPROVAL_ID, build_workflow
from backend.db import ACTIVE, Approval, Workflow, create_tables, database_url
from backend.link import Link, RedisLink
from backend.schemas import ActionResult
from backend.settings import first_line, start_logging

logger = logging.getLogger("opspilot")
# ADK prints a traceback for every failed attempt, even if the next one works. The history shows
# those attempts, and a workflow that fails for good is logged below.
logging.getLogger("google_adk.google.adk.workflow._node_runner").setLevel(logging.CRITICAL)

APP, USER = "opspilot", "owner"
MAX_STARTS = 3  # a workflow that takes the whole service down every time is given up
MAX_PARALLEL = 2  # more would mostly wait for the model's rate limit
LOOK_AGAIN = 30  # seconds until it looks for work without being asked
PAUSE = 5  # seconds to wait after the database did not answer
REPORT_EVERY = 5

NO_DATABASE = (OSError, DBAPIError)


class AgentService:
    def __init__(self, url: URL, link: Link, model: BaseLlm | None = None):
        url = url.set(drivername="postgresql+asyncpg")
        self.engine = create_async_engine(url, pool_pre_ping=True)
        self.link = link
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.recorder = Recorder(self.sessions)
        self._adk = DatabaseSessionService(db_engine=self.engine)
        self._runner = Runner(
            app=App(
                name=APP,
                root_agent=build_workflow(self, model),
                plugins=[CallLogger(self.recorder)],
                resumability_config=ResumabilityConfig(is_resumable=True),
            ),
            session_service=self._adk,
        )
        self._locks = create_async_engine(url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
        self._missing: list[str] = []

    async def run(self) -> None:
        """Work until this is cancelled. Whatever is not finished then is saved and goes on later."""
        try:
            await self._prepare()
            logger.info("The agent service is ready.")
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(self._keep_reporting())
                tasks.create_task(self._check_settings())
                for _ in range(MAX_PARALLEL):
                    tasks.create_task(self._work())
        finally:
            await self._runner.close()
            await self._locks.dispose()
            await self.engine.dispose()

    async def _prepare(self) -> None:
        """Create the tables that are missing, also those of ADK. The database may still be starting."""
        while True:
            try:
                async with self.engine.begin() as connection:
                    await connection.run_sync(create_tables)
                    await self._adk.prepare_tables()  # inside, so that the lock covers it as well
                return
            except NO_DATABASE as error:
                logger.warning("The database does not answer (%s). Trying again.", first_line(error))
                await asyncio.sleep(PAUSE)

    async def _report(self) -> None:
        """Say "I am here": to the API, and to whoever checks this container."""
        alive.show()
        await self.link.report({"model": model_name(), "missing_settings": self._missing})

    async def _keep_reporting(self) -> None:
        while True:
            await self._report()
            await asyncio.sleep(REPORT_EVERY)

    async def _check_settings(self) -> None:
        """This takes seconds, because it loads LiteLLM. The first plan is quicker for it."""
        self._missing = await asyncio.to_thread(missing_settings)
        await self._report()

    # ---- what the graph calls (see Services in agents/sprint_workflow/agent.py) ----------

    async def past_comments(self) -> list[str]:
        async with self.sessions() as db:
            newest = select(Approval.comment).where(Approval.comment != "")
            return [*await db.scalars(newest.order_by(Approval.decided_at.desc()).limit(5))]

    async def execute(self, workflow_id: str) -> list[ActionResult]:
        return await execute_approved(self.sessions, workflow_id)

    def record(self, workflow_id: str, name: str, given: Any) -> Any:
        return self.recorder.record(workflow_id, name, given)

    # ---- finding work -----------------------------------------------------------------------

    async def _work(self) -> None:
        """Take one workflow after the other. Several of these run at the same time."""
        while True:
            try:
                while await self._take_one():
                    pass
            except NO_DATABASE as error:
                logger.warning("The database does not answer (%s). Trying again.", first_line(error))
                await asyncio.sleep(PAUSE)
            except Exception:
                logger.exception("Something unexpected went wrong while looking for work")
                await asyncio.sleep(PAUSE)
            else:
                await self.link.wait(LOOK_AGAIN)

    async def _take_one(self) -> bool:
        """Work on the next workflow that nobody else is working on. False if there is none.

        A PostgreSQL lock makes sure that two services never drive the same workflow. If this
        process dies, PostgreSQL frees the lock, and another service continues from there. And if
        PostgreSQL loses the lock, this one stops at once, because another may already continue.
        """
        async with self.sessions() as db:
            # Approved plans go first: they take only seconds, and a person has just clicked.
            order = (Workflow.status != "executing", Workflow.updated_at)
            waiting = select(Workflow.id).where(Workflow.status.in_(ACTIVE)).order_by(*order)
            candidates = (await db.scalars(waiting)).all()
        async with self._locks.connect() as connection:
            for workflow_id in candidates:
                key = func.hashtextextended(workflow_id, 0)
                if await connection.scalar(select(func.pg_try_advisory_lock(key))):
                    async with _only_with(connection):
                        await self._drive(workflow_id)
                    # Closing the connection would free it as well, but a moment too late: the next
                    # look, right after this, has to find a workflow that was approved meanwhile.
                    await connection.execute(select(func.pg_advisory_unlock(key)))
                    return True
        return False

    # ---- moving a workflow forward ----------------------------------------------------------

    async def _drive(self, workflow_id: str) -> None:
        if not await self._may_run(workflow_id):
            return
        # The new status is always saved last: whoever sees it can also see every step.
        try:
            state = await self._run_graph(workflow_id)
            await self.recorder.interrupt_open(workflow_id)
            await self._save_result(workflow_id, state)
        except Exception as error:
            logger.exception("Workflow %s failed", workflow_id)
            await self.recorder.interrupt_open(workflow_id)
            await self._finish(workflow_id, status="failed", error=explain(error))

    async def _may_run(self, workflow_id: str) -> bool:
        async with self.sessions.begin() as db:
            workflow = await db.get(Workflow, workflow_id, with_for_update=True)
            if workflow is None or workflow.status not in ACTIVE:
                return False  # another service finished it a moment ago
            if workflow.starts >= MAX_STARTS:
                logger.error("Workflow %s is given up", workflow_id)
                workflow.status = "failed"
                workflow.error = f"The agent service stopped {MAX_STARTS} times while working on this."
            else:
                workflow.starts += 1
                again = " again, after it was cut off" if workflow.starts > 1 else ""
                logger.info("Workflow %s: %s%s", workflow_id, workflow.status, again)
        await self.recorder.interrupt_open(workflow_id)
        return workflow.status in ACTIVE

    async def _run_graph(self, workflow_id: str) -> dict[str, Any]:
        """Run the graph until it finishes or waits for a person. Returns ADK's saved state."""
        async with self.sessions() as db:
            workflow = await db.get_one(Workflow, workflow_id)
            approval = await db.get(Approval, workflow_id)
        where = {"app_name": APP, "user_id": USER, "session_id": workflow_id}
        session = await self._adk.get_session(**where) or await self._adk.create_session(**where)
        started = next((e for e in session.events if e.author == "user"), None)

        turn: dict[str, Any] = {}
        if started is None:
            turn["new_message"] = types.Content(role="user", parts=[types.Part(text=workflow.request)])
        else:
            turn["invocation_id"] = started.invocation_id
            await self._answer_lost_calls(session)
            if approval and not _is_answered(session):
                turn["new_message"] = _answer(approval)
        async for _ in self._runner.run_async(user_id=USER, session_id=workflow_id, **turn):
            pass
        session = await self._adk.get_session(**where)
        return dict(session.state) if session else {}

    async def _answer_lost_calls(self, session: Session) -> None:
        """Tell the agents about tool calls that a crash cut off.

        ADK takes a call without an answer for a question to a person. It would pause that
        agent and then go on without its result.
        """
        answered = {r.id for e in session.events for r in e.get_function_responses()}
        for event in list(session.events):
            lost = [c for c in event.get_function_calls() if c.id not in answered and c.id != APPROVAL_ID]
            if not lost:
                continue
            problem = {"error": "This call was interrupted. Make it again if you still need it."}
            parts = [
                types.Part(function_response=types.FunctionResponse(id=c.id, name=c.name, response=problem))
                for c in lost
            ]
            await self._adk.append_event(
                session,
                Event(
                    author=event.author,
                    invocation_id=event.invocation_id,
                    branch=event.branch,
                    isolation_scope=event.isolation_scope,
                    node_info=event.node_info,
                    content=types.Content(role="user", parts=parts),
                ),
            )

    async def _save_result(self, workflow_id: str, state: dict[str, Any]) -> None:
        if outcome := state.get("outcome"):
            result = {"message": outcome["message"], "actions": outcome["actions"]}
            await self._finish(workflow_id, status=outcome["status"], result=result)
        elif state.get("proposal"):
            await self._finish(workflow_id, status="awaiting_approval", proposal=state["proposal"])
        else:
            await self._finish(workflow_id, status="failed", error="The workflow stopped without a result.")

    async def _finish(self, workflow_id: str, status: str, **values: Any) -> None:
        """Save where the workflow got to. From here on it needs a person, or nothing more."""
        async with self.sessions.begin() as db:
            values |= {"status": status, "starts": 0}
            await db.execute(update(Workflow).where(Workflow.id == workflow_id).values(**values))
        logger.info("Workflow %s: %s", workflow_id, status)


@asynccontextmanager
async def _only_with(connection: AsyncConnection) -> AsyncIterator[None]:
    """Stop what happens inside, with a TimeoutError, as soon as this connection is lost."""
    postgres = (await connection.get_raw_connection()).driver_connection
    async with asyncio.timeout(None) as still_connected:

        def stop(_: object) -> None:
            with suppress(RuntimeError):  # it finished in the same moment
                still_connected.reschedule(0)

        postgres.add_termination_listener(stop)
        try:
            yield
        finally:
            postgres.remove_termination_listener(stop)


def _is_answered(session: Session) -> bool:
    return any(r.id == APPROVAL_ID for e in session.events for r in e.get_function_responses())


def _answer(approval: Approval) -> types.Content:
    decision = {"decision": approval.decision, "comment": approval.comment, "actions": approval.actions}
    response = types.FunctionResponse(id=APPROVAL_ID, name="adk_request_input", response=decision)
    return types.Content(role="user", parts=[types.Part(function_response=response)])


# ---- errors ------------------------------------------------------------------------------------


def explain(error: BaseException) -> str:
    """One or two sentences for the person who reads it. The full error is in the server log."""
    causes: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and current not in causes:
        causes.append(current)
        current = current.__cause__ or current.__context__
    for cause in causes:
        if isinstance(cause, (ToolFailed, McpUnavailable, ModelLimit, ActionsFailed, NotApproved)):
            return str(cause)
    names = {type(cause).__name__ for cause in causes}
    if "AuthenticationError" in names:
        return "The model provider refused the API key. Check it in .env, then retry."
    if "RateLimitError" in names:
        return "The model's rate limit is used up. Wait a few minutes, then retry."
    if names & {"Timeout", "NodeTimeoutError", "APIConnectionError", "ServiceUnavailableError"}:
        return "The model did not answer in time. Retry to continue from this step."
    if names & {"ValidationError", "JSONDecodeError", "EmptyAnswer"}:
        return "The model's answers could not be used. Retry, or set another OPSPILOT_MODEL in .env."
    return f"{type(error).__name__}: {first_line(error)}"


# ---- as a service of its own -------------------------------------------------------------------------


def main(model: BaseLlm | None = None) -> None:
    """Tests pass a scripted model."""
    start_logging()
    redis_url = os.getenv("REDIS_URL")
    if not redis_url:
        sys.exit("Set REDIS_URL. Without it, the agents run inside `python main.py`.")

    async def run() -> None:
        if sys.platform != "win32":  # Docker and Kubernetes stop a container with this signal
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
        await AgentService(database_url(), RedisLink(redis_url), model).run()

    with suppress(asyncio.CancelledError, KeyboardInterrupt):
        asyncio.run(run())


if __name__ == "__main__":
    main()
