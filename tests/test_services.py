"""The API, the agent service and the MCP server as services of their own, the way containers run them."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager

import asyncpg
import httpx
import pytest
from sqlalchemy import inspect, make_url, select, text, update

import agents.service
import main
from agents import alive
from agents.service import AgentService
from backend.db import Approval, Workflow, create_tables, open_engine
from backend.link import LocalLink, RedisLink
from backend.settings import load_settings
from mcp_server.approval import load_secret
from tests.conftest import Client, agent_service, api, approval, serve
from tests.scripted_model import ScriptedModel

NO_REDIS = "redis://127.0.0.1:9/0"


# ---- over Redis ------------------------------------------------------------------------------------


async def test_two_agent_services_share_the_work(github, mcp_http, database, redis_url):
    link = RedisLink(redis_url)
    async with (
        agent_service(database, RedisLink(redis_url), ScriptedModel()),
        agent_service(database, RedisLink(redis_url), ScriptedModel()),
        api(database, link) as client,
    ):
        started = await asyncio.gather(*(client.start(f"Plan {n}") for n in range(3)))
        await asyncio.gather(*(client.wait(workflow_id, "awaiting_approval") for workflow_id in started))
        assert github.count("POST", "/issues") == 0
        await asyncio.gather(*(client.decide(workflow_id) for workflow_id in started))
        await asyncio.gather(*(client.wait(workflow_id, "completed") for workflow_id in started))
        for workflow_id in started:
            steps = [e["name"] for e in await client.history(workflow_id, "step")]
            assert len(steps) == len(set(steps)) == 7
    assert len(github.created_by_opspilot()) == 6


async def test_without_redis_it_only_takes_longer(github, mcp_http, database, monkeypatch):
    monkeypatch.setattr("backend.link.PAUSE", 0.2)
    async with (
        agent_service(database, RedisLink(NO_REDIS), ScriptedModel()),
        api(database, RedisLink(NO_REDIS)) as client,
    ):
        workflow_id = await client.start()
        await client.wait(workflow_id, "awaiting_approval")
        await client.decide(workflow_id)
        await client.wait(workflow_id, "completed")
        assert (await client.get("/health")).json()["agents"] is None  # nobody can tell
    assert len(github.created_by_opspilot()) == 2


async def test_a_lost_call_is_made_up_for(github, mcp_http, database, redis_url, monkeypatch):
    """Redis was emptied after the call, or it went away together with the service that took it."""
    monkeypatch.setattr(agents.service, "LOOK_AGAIN", 0.5)
    monkeypatch.setattr(RedisLink, "wake", lambda self, workflow_id: None)
    async with (
        agent_service(database, RedisLink(redis_url), ScriptedModel()),
        api(database, RedisLink(redis_url)) as client,
    ):
        await client.wait(await client.start(), "awaiting_approval")


async def test_the_api_knows_which_agent_services_are_there(database, redis_url, monkeypatch):
    monkeypatch.setattr("backend.link.EXPIRES", 1)
    monkeypatch.setattr(agents.service, "REPORT_EVERY", 0.2)
    one, two = RedisLink(redis_url), RedisLink(redis_url)
    one._name, two._name = "one", "two"  # normally the name of the container
    async with api(database, RedisLink(redis_url)) as client:
        assert (await client.get("/health")).json()["agents"] == []
        async with agent_service(database, one, ScriptedModel()):
            async with agent_service(database, two, ScriptedModel()):
                await client.wait_for_agents(lambda found: len(found) == 2)
            await client.wait_for_agents(lambda found: len(found) == 1)
        await client.wait_for_agents(lambda found: found == [])


async def test_a_call_before_the_agents_are_ready_is_not_lost():
    link = LocalLink(asyncio.get_running_loop())
    await asyncio.to_thread(link.wake, "a workflow")
    started = time.monotonic()
    await link.wait(20)
    assert time.monotonic() - started < 5
    await link.wait(0.01)  # and it counts only once: this ends because the time is over


async def test_all_services_can_start_at_the_same_moment(database):
    """All of them find an empty database and want to create the tables."""
    url = make_url(database)
    engine = open_engine(url)

    def prepare_api() -> None:
        main.prepare_database(engine)

    services = [AgentService(url, None, ScriptedModel()) for _ in range(3)]
    await asyncio.gather(
        *(service._prepare() for service in services), *(asyncio.to_thread(prepare_api) for _ in range(3))
    )
    tables = set(inspect(engine).get_table_names())
    assert {"workflows", "approvals", "sessions", "events"} <= tables
    for service in services:
        await service.engine.dispose()
    engine.dispose()


async def test_a_database_that_comes_later(postgres, database, caplog, monkeypatch):
    """Kubernetes starts everything at the same moment, so a service can be there before its database."""
    monkeypatch.setattr(agents.service, "PAUSE", 0.1)
    url = make_url(database)
    admin = await asyncpg.connect(postgres)
    await admin.execute(f"DROP DATABASE {url.database}")
    engine, service = open_engine(url), AgentService(url, None, ScriptedModel())
    waiting = asyncio.gather(asyncio.to_thread(main.prepare_database, engine), service._prepare())
    await asyncio.sleep(1)
    assert not waiting.done()
    await admin.execute(f"CREATE DATABASE {url.database}")
    await asyncio.wait_for(waiting, 20)
    said = {record.getMessage() for record in caplog.records if record.name == "opspilot"}
    assert len(said) == 2  # the API in its own words, and the agent service
    for message in said:
        assert f'database "{url.database}" does not exist' in message
        assert "sqlalchemy" not in message
    await service.engine.dispose()
    engine.dispose()
    await admin.close()


# ---- the agent service cannot write what nobody approved ------------------------------------------------


async def refused(client: Client, workflow_id: str) -> str:
    """Let the agent service work on it, as if somebody had taken it over, and see what it achieves."""
    client.service.link.wake(workflow_id)
    return (await client.wait(workflow_id, "failed"))["error"]


async def test_an_approval_that_no_person_gave(client, github):
    """The database says that somebody approved, but the signature of the backend is missing."""
    workflow_id = await client.start()
    await client.wait(workflow_id, "awaiting_approval")
    async with client.service.sessions.begin() as db:
        db.add(Approval(workflow_id=workflow_id, decision="approve", comment="", signatures={}))
        (await db.get(Workflow, workflow_id)).status = "executing"
    assert "this action has no valid approval" in await refused(client, workflow_id)
    assert github.count("POST", "/issues") == 0


@pytest.mark.parametrize("part", ["title", "body", "labels"])
async def test_a_plan_that_changed_after_the_approval(client, github, part):
    workflow_id = await client.start()
    await client.wait(workflow_id, "awaiting_approval")
    async with client.service.sessions.begin() as db:
        workflow = await db.get(Workflow, workflow_id)
        db.add(approval(workflow))
        first, second = workflow.proposal["actions"]
        changed = [{**first, part: ["other"] if part == "labels" else "Something else"}, second]
        workflow.proposal = {**workflow.proposal, "actions": changed}
        workflow.status = "executing"
    assert "this action has no valid approval" in await refused(client, workflow_id)
    assert len(github.created_by_opspilot()) == 1  # only the one that did not change


async def test_a_dry_run_cannot_turn_into_a_write(client, github, monkeypatch):
    """A person approved a dry run, and afterwards the database says that it was meant for real."""
    workflow_id = await client.start(dry_run=True)
    await client.wait(workflow_id, "awaiting_approval")
    with monkeypatch.context() as unheard:
        unheard.setattr(client.service.link, "wake", lambda workflow_id: None)
        assert (await client.decide(workflow_id)).status_code == 202
    async with client.service.sessions.begin() as db:
        assert (await db.get(Approval, workflow_id)).signatures is None
        (await db.get(Workflow, workflow_id)).dry_run = False
    assert "this action has no valid approval" in await refused(client, workflow_id)
    assert github.count("POST", "/issues") == 0


async def test_the_page_never_sees_the_signatures(client):
    workflow_id = await client.start()
    await client.wait(workflow_id, "awaiting_approval")
    answer = await client.decide(workflow_id)
    async with client.service.sessions() as db:
        signatures = (await db.scalars(select(Approval.signatures))).one()
    everything = answer.text + (await client.get(f"/workflows/{workflow_id}/history")).text
    assert len(signatures) == 2
    assert not any(signature in everything for signature in signatures.values())


# ---- real processes --------------------------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@contextmanager
def process(*command: str, **settings: str):
    """A service with exactly the settings that its container gets, and no others."""
    system = {k: v for k, v in os.environ.items() if k.upper() in ("PATH", "SYSTEMROOT", "TEMP", "TMP")}
    running = subprocess.Popen([sys.executable, "-m", *command], env=system | settings)
    try:
        yield running
    finally:
        running.kill()
        running.wait()


async def answers(url: str) -> None:
    async with httpx.AsyncClient() as http:
        for _ in range(300):
            try:
                return (await http.get(url)).raise_for_status()
            except httpx.HTTPError:
                await asyncio.sleep(0.2)
    pytest.fail(f"{url} does not answer")


async def test_every_service_alone_and_the_agents_get_killed(github, database, redis_url):
    """Like `docker compose up`, with the same settings for each service, and then a crash."""
    api_port, mcp_port = free_port(), free_port()
    shared = {"DATABASE_URL": database, "REDIS_URL": redis_url}
    knows_github = {
        "GITHUB_API_URL": github.url,
        "GITHUB_TOKEN": "t",
        "GITHUB_REPO": os.environ["GITHUB_REPO"],
    }
    for_mcp = {**knows_github, "APPROVAL_SECRET": "only two know it", "MCP_PORT": str(mcp_port)}
    for_api = {**shared, "APPROVAL_SECRET": "only two know it", "OPSPILOT_PORT": str(api_port)}
    for_agents = {**shared, "MCP_SERVER_URL": f"http://127.0.0.1:{mcp_port}/mcp"}
    with (
        process("mcp_server.server", "--http", **for_mcp),
        process("tests.crash_server", "api", **for_api),
    ):
        await answers(f"http://127.0.0.1:{mcp_port}/health")
        await answers(f"http://127.0.0.1:{api_port}/health")
        async with Client(base_url=f"http://127.0.0.1:{api_port}", timeout=20) as client:
            workflow_id = await client.start()
            assert (await client.get("/health")).json()["agents"] == []  # nobody is there, and it waits
            with process("tests.crash_server", "agents", "planning_agent", **for_agents) as first:
                assert await asyncio.to_thread(first.wait, 60) == 9
            assert (await client.get(f"/workflows/{workflow_id}")).json()["status"] == "running"
            with process("tests.crash_server", "agents", **for_agents):
                await client.wait(workflow_id, "awaiting_approval", seconds=60)
                await client.decide(workflow_id)
                await client.wait(workflow_id, "completed")
            history = await client.history(workflow_id, "agent")
    assert [e["status"] for e in history if e["name"] == "planning_agent"] == ["interrupted", "completed"]
    assert [e["name"] for e in history].count("issue_agent") == 1  # that was done before the crash
    assert len(github.created_by_opspilot()) == 2


@pytest.mark.parametrize(
    ("module", "not_needed"),
    [
        ("main", ["agents", "google.adk", "litellm", "mcp", "mcp_server.server", "fastapi"]),
        ("mcp_server.server", ["agents", "backend", "google.adk", "litellm", "sqlalchemy", "flask"]),
        ("agents.service", ["flask", "waitress", "mcp_server"]),
        ("agents.alive", ["google.adk", "sqlalchemy"]),
    ],
)
def test_a_service_does_not_load_what_its_image_leaves_out(module, not_needed):
    code = f"import json, sys, {module}; print(json.dumps([m for m in {not_needed} if m in sys.modules]))"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert json.loads(done.stdout.strip().splitlines()[-1]) == [], done.stderr


# ---- starting -----------------------------------------------------------------------------------------


def test_the_api_needs_the_same_secret_as_a_separate_mcp_server(monkeypatch):
    monkeypatch.setattr(main, "load_settings", lambda: None)
    monkeypatch.setenv("APPROVAL_SECRET", "")
    monkeypatch.setenv("REDIS_URL", NO_REDIS)
    with pytest.raises(SystemExit, match="Set APPROVAL_SECRET"):
        main.main()


def test_the_agent_service_needs_redis(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    with pytest.raises(SystemExit, match="Set REDIS_URL"):
        agents.service.main()


def test_the_secret_stays_the_same_after_a_restart(monkeypatch, tmp_path):
    found = []
    for _ in range(2):
        monkeypatch.setenv("APPROVAL_SECRET", "")
        load_secret(tmp_path / "data" / "secret")
        found.append(os.environ["APPROVAL_SECRET"])
    assert found[0] == found[1] and len(found[0]) == 64
    monkeypatch.setenv("APPROVAL_SECRET", "chosen by a person")
    load_secret(tmp_path / "data" / "secret")
    assert os.environ["APPROVAL_SECRET"] == "chosen by a person"


def test_an_empty_variable_does_not_count_as_a_setting(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("OPSPILOT_MODEL=from the file\nGEMINI_API_KEY=\n")
    monkeypatch.setenv("OPSPILOT_MODEL", "")
    monkeypatch.setenv("GROQ_API_KEY", "")
    load_settings(tmp_path / ".env")
    assert os.environ["OPSPILOT_MODEL"] == "from the file"
    assert "GROQ_API_KEY" not in os.environ and "GEMINI_API_KEY" not in os.environ


async def test_a_database_from_before_the_services_were_split(github, mcp_http, database):
    """It gets the new columns and keeps what is in it."""
    engine = open_engine(make_url(database))
    with engine.begin() as connection:
        create_tables(connection)
        for change in (
            "ALTER TABLE approvals DROP COLUMN signatures",
            "ALTER TABLE workflows DROP COLUMN starts",
            "ALTER TABLE workflows ADD COLUMN recoveries INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE workflows ALTER COLUMN recoveries DROP DEFAULT",
            "INSERT INTO workflows (id, request, dry_run, status, recoveries)"
            " VALUES ('old', 'Plan a sprint', true, 'completed', 0)",
        ):
            connection.execute(text(change))
    engine.dispose()
    async with serve(database, ScriptedModel()) as client:
        assert (await client.get("/workflows/old")).json()["status"] == "completed"
        workflow_id = await client.start()
        await client.wait(workflow_id, "awaiting_approval")
        await client.decide(workflow_id)
        await client.wait(workflow_id, "completed")


def test_sign_of_life(monkeypatch, tmp_path):
    monkeypatch.setattr(alive, "FILE", tmp_path / "alive")
    with pytest.raises(SystemExit, match="has not started yet"):
        alive.main()
    alive.show()
    alive.main()
    os.utime(alive.FILE, (time.time() - 100,) * 2)
    with pytest.raises(SystemExit, match="for 100 seconds"):
        alive.main()


async def test_a_workflow_that_ends_well_starts_from_zero(client):
    """Only starts in a row without an end count towards giving up."""
    workflow_id = await client.start()
    await client.wait(workflow_id, "awaiting_approval")
    async with client.service.sessions.begin() as db:
        assert (await db.get(Workflow, workflow_id)).starts == 0
        await db.execute(update(Workflow).values(starts=2))
    await client.decide(workflow_id)
    await client.wait(workflow_id, "completed")
