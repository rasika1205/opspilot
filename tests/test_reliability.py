"""Crashes, retries and restarts. The rule everywhere: go on where it stopped, write once."""

import asyncio
import os
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager

import pytest
from google.adk.workflow import node
from google.genai import types
from pydantic import PrivateAttr
from sqlalchemy import select, text

import agents.sprint_workflow.agent as graph
from agents.common import ModelLimit
from agents.executor import NotApproved, execute_approved
from agents.mcp_client import GitHubMcp
from agents.service import MAX_STARTS, AgentService
from backend.db import ExecutedAction, Workflow
from tests.conftest import Client, PowerCut, approval, serve
from tests.scripted_model import GOOD, INSTRUCTIONS, ScriptedModel


def rate_limited() -> Exception:
    import litellm  # takes many seconds, and most tests here do not need it

    return litellm.RateLimitError("Slow down", llm_provider="groq", model="scripted")


def wrong_key() -> Exception:
    import litellm

    return litellm.AuthenticationError("Invalid key sk-secret", llm_provider="groq", model="scripted")


# ---- creating issues exactly once ----------------------------------------------------------


async def approved_workflow(client: Client) -> str:
    """A workflow that a person approved, but that has not written anything yet."""
    workflow_id = await client.start()
    await client.wait(workflow_id, "awaiting_approval")
    async with client.service.sessions.begin() as db:
        workflow = await db.get(Workflow, workflow_id)
        db.add(approval(workflow))
        workflow.status = "executing"
    return workflow_id


async def test_crash_between_create_issue_and_record_result(client, github, monkeypatch):
    """The case from the plan: GitHub has the issue, but the program died before it could note that."""
    workflow_id = await approved_workflow(client)
    sessions = client.service.sessions

    call = GitHubMcp.call

    async def create_then_die(self, tool, **arguments):
        await call(self, tool, **arguments)
        raise PowerCut

    with monkeypatch.context() as patch:
        patch.setattr(GitHubMcp, "call", create_then_die)
        with pytest.raises((PowerCut, BaseExceptionGroup)):
            await execute_approved(sessions, workflow_id)

    assert len(github.created_by_opspilot()) == 1
    async with sessions() as db:
        assert [a.status for a in await db.scalars(select(ExecutedAction))] == ["intent"]

    results = await execute_approved(sessions, workflow_id)
    assert [(r.status, r.recovered) for r in results] == [("done", True), ("done", False)]
    assert len(github.created_by_opspilot()) == 2

    again = await execute_approved(sessions, workflow_id)
    assert [r.issue_number for r in again] == [r.issue_number for r in results]
    assert github.count("POST", "/issues") == 2


async def test_nothing_runs_without_a_saved_approval(client, github):
    """Even if something calls the executor directly."""
    workflow_id = await client.start()
    await client.wait(workflow_id, "awaiting_approval")
    with pytest.raises(NotApproved):
        await execute_approved(client.service.sessions, workflow_id)
    async with client.service.sessions.begin() as db:
        db.add(approval(await db.get(Workflow, workflow_id), "reject"))
    with pytest.raises(NotApproved):
        await execute_approved(client.service.sessions, workflow_id)
    assert github.count("POST", "/issues") == 0


async def test_lost_answer_from_github(client, github):
    workflow_id = await client.start()
    await client.wait(workflow_id, "awaiting_approval")
    github.lose_next_answer = True
    await client.decide(workflow_id)
    done = await client.wait(workflow_id, "completed")
    assert [a["recovered"] for a in done["result"]["actions"]] == [True, False]
    assert len(github.created_by_opspilot()) == 2


async def test_retry_only_does_what_is_missing(client, github):
    """The first issue works, the second is refused. A retry must not repeat the first."""
    workflow_id = await client.start()
    await client.wait(workflow_id, "awaiting_approval")

    def refuse_second() -> None:
        if len(github.created_by_opspilot()) == 1:
            github.fail_next(403)

    github.after_create = refuse_second
    await client.decide(workflow_id)
    failed = await client.wait(workflow_id, "failed")
    assert "Triage" in failed["error"] and "does not have permission" in failed["error"]
    github.after_create = None

    assert (await client.post(f"/workflows/{workflow_id}/retry")).status_code == 202
    done = await client.wait(workflow_id, "completed")
    assert [a["status"] for a in done["result"]["actions"]] == ["done", "done"]
    assert len(github.created_by_opspilot()) == 2


# ---- the model and the servers it depends on ---------------------------------------------------


async def test_temporary_model_problems_are_retried(github, mcp_http, database):
    plan = GOOD["planning_agent"][0]
    only_thoughts = types.Part(text="Let me look at the issues", thought=True)
    model = ScriptedModel(
        coordinator=[rate_limited(), rate_limited(), *GOOD["coordinator"]],
        issue_agent=[only_thoughts, *GOOD["issue_agent"]],
        planning_agent=["", "this is not JSON", '{"estimates": [{"issue_number": "x"}]}', plan],
    )
    async with serve(database, model) as client:
        workflow_id = await client.start()
        await client.wait(workflow_id, "awaiting_approval")
        agents = [(e["name"], e["status"]) for e in await client.history(workflow_id, "agent")]
    assert agents == [
        ("coordinator", "failed"),
        ("coordinator", "failed"),
        ("coordinator", "completed"),
        ("issue_agent", "failed"),
        ("issue_agent", "completed"),
        ("planning_agent", "failed"),
        ("planning_agent", "failed"),
        ("planning_agent", "failed"),
        ("planning_agent", "completed"),
        ("review_agent", "completed"),
    ]


@pytest.mark.parametrize(
    ("problem", "shown"),
    [
        (wrong_key, "The model provider refused the API key. Check it in .env, then retry."),
        (lambda: ModelLimit("Retry in about 12 minutes."), "Retry in about 12 minutes."),
    ],
)
async def test_retry_continues_from_the_failed_step(github, mcp_http, database, problem, shown):
    model = ScriptedModel(planning_agent=[problem(), *GOOD["planning_agent"]])
    async with serve(database, model) as client:
        workflow_id = await client.start()
        failed = await client.wait(workflow_id, "failed")
        assert failed["error"] == shown
        assert len(model.calls("planning_agent")) == 1  # neither is worth another try right now
        await client.post(f"/workflows/{workflow_id}/retry")
        await client.wait(workflow_id, "awaiting_approval")
        await client.decide(workflow_id)
        await client.wait(workflow_id, "completed")
    assert len(model.calls("coordinator")) == 1
    assert len(model.calls("issue_agent")) == 2  # one tool call and one answer, from the first run
    assert len(github.created_by_opspilot()) == 2


async def test_github_problem_then_retry(client, github):
    github.fail_next(401, times=50)
    workflow_id = await client.start()
    failed = await client.wait(workflow_id, "failed")
    assert "the token is wrong or expired" in failed["error"]
    github.failures.clear()
    await client.post(f"/workflows/{workflow_id}/retry")
    await client.wait(workflow_id, "awaiting_approval")


async def test_mcp_server_down_then_retry(client, mcp_url, monkeypatch):
    monkeypatch.setenv("MCP_SERVER_URL", "http://127.0.0.1:9/mcp")
    workflow_id = await client.start()
    failed = await client.wait(workflow_id, "failed")
    assert "The MCP server could not be reached" in failed["error"]
    monkeypatch.setenv("MCP_SERVER_URL", mcp_url)
    await client.post(f"/workflows/{workflow_id}/retry")
    await client.wait(workflow_id, "awaiting_approval")


# ---- restarts ------------------------------------------------------------------------------------


async def test_approval_survives_a_restart(github, mcp_http, database):
    async with serve(database, ScriptedModel()) as client:
        workflow_id = await client.start()
        before = await client.wait(workflow_id, "awaiting_approval")
    model = ScriptedModel()
    async with serve(database, model) as client:
        assert (await client.get(f"/workflows/{workflow_id}")).json()["proposal"] == before["proposal"]
        await client.decide(workflow_id)
        await client.wait(workflow_id, "completed")
    assert all(not model.calls(agent) for agent in GOOD)  # nothing had to be thought through again
    assert len(github.created_by_opspilot()) == 2


async def test_stopping_the_server_does_not_fail_the_workflow(github, mcp_http, database):
    async with serve(database, ScriptedModel(planning_agent=[rate_limited()])) as client:
        workflow_id = await client.start()
        for _ in range(1000):
            if any(e["name"] == "planning_agent" for e in await client.history(workflow_id)):
                break
            await asyncio.sleep(0.01)
    async with serve(database, ScriptedModel()) as client:
        await client.wait(workflow_id, "awaiting_approval")


class HangsOnce(ScriptedModel):
    """The first call of the Planning Agent never ends."""

    _hung: bool = PrivateAttr(default=False)

    async def generate_content_async(self, llm_request, stream=False):
        if INSTRUCTIONS["planning_agent"] in str(llm_request.config.system_instruction) and not self._hung:
            self._hung = True
            await asyncio.sleep(3600)
        async for response in super().generate_content_async(llm_request, stream):
            yield response


async def test_a_model_that_does_not_answer(github, mcp_http, database, monkeypatch):
    def impatient(created, **options):
        limit = {"timeout": 0.5} if getattr(created, "name", None) == "planning_agent" else {}
        return node(created, **options | limit)

    monkeypatch.setattr(graph, "node", impatient)
    async with serve(database, HangsOnce()) as client:
        workflow_id = await client.start()
        await client.wait(workflow_id, "awaiting_approval")
        calls = [e for e in await client.history(workflow_id) if e["name"] == "planning_agent"]
    assert (calls[0]["status"], calls[0]["error"]) == ("failed", "No answer in time")
    assert (calls[-1]["status"], calls[-1]["error"]) == ("completed", None)


async def test_who_loses_the_lock_stops_at_once(github, mcp_http, database, monkeypatch):
    """PostgreSQL started again, so its locks are gone, and somebody else takes over this workflow.
    Two must never work on the same one: both could write the same issue."""
    run_graph, at_work, together = AgentService._run_graph, [], []

    async def watched(self, workflow_id):
        at_work.append(workflow_id)
        together.append(len(at_work))
        try:
            return await run_graph(self, workflow_id)
        finally:
            at_work.remove(workflow_id)

    monkeypatch.setattr(AgentService, "_run_graph", watched)
    async with serve(database, HangsOnce()) as client:
        workflow_id = await client.start()
        while not any(e["name"] == "planning_agent" for e in await client.history(workflow_id)):
            pass
        async with client.service.engine.connect() as db:
            here = "database = (SELECT oid FROM pg_database WHERE datname = current_database())"
            lost = f"SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory' AND {here}"
            assert (await db.scalars(text(lost))).all() == [True]
        client.service.link.wake(workflow_id)
        await client.wait(workflow_id, "awaiting_approval")
        calls = [e["status"] for e in await client.history(workflow_id) if e["name"] == "planning_agent"]
    assert calls == ["interrupted", "completed"]
    assert max(together) == 1


@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_decision_saved_but_not_passed_on(github, mcp_http, database, decision):
    """The process died right after it saved the decision."""
    async with serve(database, ScriptedModel()) as client:
        workflow_id = await client.start()
        await client.wait(workflow_id, "awaiting_approval")
        async with client.service.sessions.begin() as db:
            workflow = await db.get(Workflow, workflow_id)
            db.add(approval(workflow, decision))
            workflow.status = "executing" if decision == "approve" else "running"
    async with serve(database, ScriptedModel()) as client:
        await client.wait(workflow_id, "completed" if decision == "approve" else "rejected")
    assert len(github.created_by_opspilot()) == (2 if decision == "approve" else 0)


async def test_paused_but_status_not_saved(github, mcp_http, database):
    """The process died after ADK saved the pause and before we saved the status."""
    async with serve(database, ScriptedModel()) as client:
        workflow_id = await client.start()
        await client.wait(workflow_id, "awaiting_approval")
        async with client.service.sessions.begin() as db:
            workflow = await db.get(Workflow, workflow_id)
            workflow.status, workflow.proposal = "running", None
    model = ScriptedModel()
    async with serve(database, model) as client:
        assert (await client.wait(workflow_id, "awaiting_approval"))["proposal"]
        assert not model.calls("review_agent")
        await client.decide(workflow_id)
        await client.wait(workflow_id, "completed")


async def test_a_workflow_that_keeps_crashing_the_server_is_given_up(github, mcp_http, database):
    async with serve(database, ScriptedModel()) as client:
        workflow_id = await client.start()
        await client.wait(workflow_id, "awaiting_approval")
        async with client.service.sessions.begin() as db:
            workflow = await db.get(Workflow, workflow_id)
            workflow.status, workflow.starts = "running", MAX_STARTS
    async with serve(database, ScriptedModel()) as client:
        failed = await client.wait(workflow_id, "failed")
        assert "stopped 3 times" in failed["error"]
        await client.post(f"/workflows/{workflow_id}/retry")
        await client.wait(workflow_id, "awaiting_approval")


async def test_two_servers_do_not_work_on_the_same_workflow(github, mcp_http, database):
    async with serve(database, ScriptedModel()) as client:
        workflow_id = await client.start()
        await client.wait(workflow_id, "awaiting_approval")
        async with client.service.sessions.begin() as db:
            workflow = await db.get(Workflow, workflow_id)
            db.add(approval(workflow))
            workflow.status = "executing"
    async with serve(database, ScriptedModel()) as one, serve(database, ScriptedModel()) as two:
        await asyncio.gather(one.wait(workflow_id, "completed"), two.wait(workflow_id, "completed"))
        names = [e["name"] for e in await one.history(workflow_id, "step")]
    assert names.count("execute") == 1
    assert github.count("POST", "/issues") == 2


# ---- a crash at every possible moment -----------------------------------------------------------------


@asynccontextmanager
async def frozen_after(client: Client, events: int):
    """Let ADK save this many events and then never anything again, like a process that died there."""
    service = client.service._adk
    append, saved = service.append_event, 0
    frozen, dead = asyncio.Event(), asyncio.Event()

    async def append_or_die(*args, **kwargs):
        nonlocal saved
        if saved >= events:
            frozen.set()
            await dead.wait()
            raise PowerCut  # also when ADK tries to save something while it is being stopped
        saved += 1
        return await append(*args, **kwargs)

    service.append_event = append_or_die
    yield frozen
    dead.set()


async def saved_events(client: Client, workflow_id: str) -> int:
    session = await client.service._adk.get_session(
        app_name="opspilot", user_id="owner", session_id=workflow_id
    )
    return len(session.events)


# How many events ADK saves for one plan and for one approval. If a new ADK version or a new
# step changes this, test_every_moment_is_covered fails and says what to put here.
PLANNING_EVENTS, EXECUTION_EVENTS = 32, 17


async def test_every_moment_is_covered(client):
    workflow_id = await client.start()
    await client.wait(workflow_id, "awaiting_approval")
    planning = await saved_events(client, workflow_id)
    await client.decide(workflow_id)
    await client.wait(workflow_id, "completed")
    execution = await saved_events(client, workflow_id) - planning
    assert (PLANNING_EVENTS, EXECUTION_EVENTS) == (planning, execution)


@pytest.mark.parametrize("events", range(PLANNING_EVENTS))
async def test_crash_after_any_event_while_planning(github, mcp_http, database, events):
    async with serve(database, ScriptedModel()) as client:
        async with frozen_after(client, events) as frozen:
            workflow_id = await client.start()
            await asyncio.wait_for(frozen.wait(), 30)
    async with serve(database, ScriptedModel()) as client:
        waiting = await client.wait(workflow_id, "awaiting_approval", seconds=20)
        assert [i["issue_number"] for i in waiting["proposal"]["plan"]["items"]] == [2, 8, 1, 4, 3]
        assert waiting["proposal"]["analysis"]["duplicate_groups"][1]["duplicates"] == [9]
        assert github.count("POST", "/issues") == 0


@pytest.mark.parametrize("events", range(EXECUTION_EVENTS))
async def test_crash_after_any_event_while_executing(github, mcp_http, database, events):
    async with serve(database, ScriptedModel()) as client:
        workflow_id = await client.start()
        await client.wait(workflow_id, "awaiting_approval")
        async with frozen_after(client, events) as frozen:
            await client.decide(workflow_id)
            await asyncio.wait_for(frozen.wait(), 30)
    async with serve(database, ScriptedModel()) as client:
        done = await client.wait(workflow_id, "completed", seconds=20)
    assert [a["status"] for a in done["result"]["actions"]] == ["done", "done"]
    assert len(github.created_by_opspilot()) == 2


# ---- real processes that really die -----------------------------------------------------------------


@asynccontextmanager
async def server_process(database: str, die_in: str = ""):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    command = [sys.executable, "-m", "tests.crash_server", "all", *filter(None, [die_in])]
    settings = {"DATABASE_URL": database, "OPSPILOT_PORT": str(port)}
    process = subprocess.Popen(command, env=os.environ | settings)  # noqa: ASYNC220
    try:
        async with Client(base_url=f"http://127.0.0.1:{port}", timeout=10) as client:
            client.process = process
            deadline = time.monotonic() + 60
            while True:
                try:
                    await client.get("/workflows")
                    break
                except Exception:
                    if process.poll() is not None:
                        break  # it died while it recovered a workflow, as asked
                    assert time.monotonic() < deadline, "the server did not start"
                    await asyncio.sleep(0.1)
            yield client
    finally:
        process.kill()
        process.wait()


async def died(process: subprocess.Popen) -> int:
    return await asyncio.wait_for(asyncio.to_thread(process.wait), 40)


@pytest.mark.parametrize("place", ["read_repository", "search_repository", "planning_agent"])
async def test_killed_while_planning(github, mcp_http, database, place):
    async with server_process(database, die_in=place) as client:
        workflow_id = await client.start()
        assert await died(client.process) == 9
    async with server_process(database) as client:
        waiting = await client.wait(workflow_id, "awaiting_approval")
        history = await client.history(workflow_id)
    assert [i["issue_number"] for i in waiting["proposal"]["plan"]["items"]] == [2, 8, 1, 4, 3]
    assert "interrupted" in [e["status"] for e in history if e["name"] == place]
    # Everything before the crash was kept: only the step it died in ran again.
    names = [e["name"] for e in history]
    issue_agent = {"issue_agent", "search_repository"}  # an agent and its tool are one step
    redone = issue_agent if place in issue_agent else {place}
    assert {n for n in names if names.count(n) > 1} <= redone
    assert github.count("POST", "/issues") == 0


async def test_killed_while_github_creates_the_issue(github, mcp_http, database):
    """GitHub itself pulls the plug: it saves the issue and kills the server before it answers."""
    async with server_process(database) as client:
        workflow_id = await client.start()
        await client.wait(workflow_id, "awaiting_approval")
        github.after_create = client.process.kill
        await client.decide(workflow_id)
        await died(client.process)
        github.after_create = None
    assert len(github.created_by_opspilot()) == 1
    async with server_process(database) as client:
        done = await client.wait(workflow_id, "completed")
    assert [a["recovered"] for a in done["result"]["actions"]] == [True, False]
    assert len(github.created_by_opspilot()) == 2
