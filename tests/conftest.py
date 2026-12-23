import asyncio
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import asyncpg
import httpx
import pixeltable_pgserver
import pytest
import redis
import waitress
from fakeredis import TcpFakeServer
from flask import Flask
from google.adk.workflow import RetryConfig
from sqlalchemy import make_url
from waitress import wasyncore

import agents.service
import agents.sprint_workflow.agent as graph
from agents.service import AgentService
from backend.api import create_app
from backend.db import Approval, Workflow, create_tables, open_engine
from backend.link import Link, LocalLink
from backend.workflows import Workflows
from mcp_server.approval import sign_action
from mcp_server.server import mcp
from tests.fake_github import REPO, FakeGitHub, running
from tests.scripted_model import ScriptedModel

TEST_DATA = Path(__file__).resolve().parents[1] / ".data" / "test-postgres"
NOT_FOR_TESTS = (
    "DATABASE_URL",
    "MCP_SERVER_URL",
    "OPSPILOT_ALLOWED_HOSTS",
    "OPSPILOT_API_KEY",
    "OPSPILOT_HOST",
    "REDIS_URL",
)


@pytest.fixture
def github(monkeypatch):
    """A fresh fake GitHub, with the environment pointing at it."""
    fake = FakeGitHub()
    with running(fake.app()) as url:
        fake.url = url
        monkeypatch.setenv("GITHUB_API_URL", url)
        monkeypatch.setenv("GITHUB_TOKEN", "test-token")
        monkeypatch.setenv("GITHUB_REPO", REPO)
        monkeypatch.setenv("GITHUB_RETRY_DELAY", "0.01")
        monkeypatch.setenv("APPROVAL_SECRET", "test-secret")
        for name in NOT_FOR_TESTS:
            monkeypatch.delenv(name, raising=False)
        yield fake


@pytest.fixture(scope="session")
def mcp_url():
    """Our MCP server over Streamable HTTP. Starting it once is much faster than a process per test."""
    with running(mcp.streamable_http_app()) as url:
        yield f"{url}/mcp"


@pytest.fixture
def mcp_http(github, mcp_url, monkeypatch):
    monkeypatch.setenv("MCP_SERVER_URL", mcp_url)


@pytest.fixture(scope="session")
def postgres():
    """A real PostgreSQL server. Parallel test processes share it."""
    TEST_DATA.mkdir(parents=True, exist_ok=True)
    return pixeltable_pgserver.get_server(TEST_DATA).get_uri()


@pytest.fixture
async def database(postgres):
    """An empty database for one test."""
    name = f"test_{uuid.uuid4().hex}"
    admin = await asyncpg.connect(postgres)
    await admin.execute(f"CREATE DATABASE {name}")
    yield make_url(postgres).set(database=name).render_as_string(hide_password=False)
    await admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
    await admin.close()


@pytest.fixture(scope="session")
def redis_server():
    """A stand-in for Redis that speaks its protocol over TCP, so the real client talks to it."""
    server = TcpFakeServer(("127.0.0.1", 0), server_type="redis")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"redis://127.0.0.1:{server.server_address[1]}/0"


@pytest.fixture
def redis_url(redis_server):
    redis.Redis.from_url(redis_server).flushall()
    return redis_server


@pytest.fixture(autouse=True)
def no_long_waits(monkeypatch):
    quick = {"initial_delay": 0.01, "max_delay": 0.02}
    monkeypatch.setattr(graph, "MODEL_RETRY", RetryConfig(**graph.MODEL_RETRY.model_dump() | quick))
    monkeypatch.setattr("agents.mcp_client.RETRY_DELAY", 0.01)
    # In a test, the agent service has to be woken. Otherwise a lost call would go unnoticed.
    monkeypatch.setattr(agents.service, "LOOK_AGAIN", 3600)
    # The real check loads LiteLLM, which takes many seconds. A scripted model does not need it.
    monkeypatch.setattr(agents.service, "missing_settings", lambda: [])


class Client(httpx.AsyncClient):
    """The API, the way the web page uses it."""

    async def start(self, request: str = "Plan a sprint with 5 issues", dry_run: bool = False) -> str:
        response = await self.post("/workflows", json={"request": request, "dry_run": dry_run})
        assert response.status_code == 202, response.text
        return response.json()["id"]

    async def decide(self, workflow_id: str, decision: str = "approve", **more) -> httpx.Response:
        return await self.post(f"/workflows/{workflow_id}/approve", json={"decision": decision, **more})

    async def wait(self, workflow_id: str, *statuses: str, seconds: float = 40) -> dict:
        deadline = time.monotonic() + seconds
        while True:
            workflow = (await self.get(f"/workflows/{workflow_id}")).json()
            if workflow["status"] in statuses:
                return workflow
            if workflow["status"] not in ("running", "executing") or time.monotonic() > deadline:
                pytest.fail(f"wanted {statuses}, but it is {workflow['status']}: {workflow['error']}")
            await asyncio.sleep(0.05)

    async def wait_for_agents(
        self, fits: Callable[[list[dict]], bool] = bool, seconds: float = 60
    ) -> list[dict]:
        """What the agent services say about themselves, as soon as it fits."""
        deadline = time.monotonic() + seconds
        while not fits(found := (await self.get("/health")).json()["agents"]):
            assert time.monotonic() < deadline, f"the agent services still say {found}"
            await asyncio.sleep(0.2)
        return found

    async def history(self, workflow_id: str, kind: str | None = None) -> list[dict]:
        entries = (await self.get(f"/workflows/{workflow_id}/history")).json()
        return [e for e in entries if kind in (None, e["kind"])]


class PowerCut(BaseException):
    """Not an Exception, so no error handling in the program can catch it."""


def approval(workflow: Workflow, decision: str = "approve") -> Approval:
    """What the API saves when a person decides."""
    actions = workflow.proposal["actions"] if decision == "approve" else []
    signatures = {a["key"]: sign_action(a["key"], a["title"], a["body"], a["labels"]) for a in actions}
    return Approval(workflow_id=workflow.id, decision=decision, comment="", signatures=signatures)


@contextmanager
def serving(app: Flask):
    """Serve the API from a thread, with the same web server as in real life."""
    server = waitress.create_server(app, host="127.0.0.1", port=0, threads=8)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.effective_port}"
    finally:
        server.trigger.pull_trigger(lambda: wasyncore.close_all(server._map))  # in the server's thread
        thread.join(10)
        server.task_dispatcher.shutdown()


@asynccontextmanager
async def agent_service(database: str, link: Link, model: ScriptedModel):
    service = AgentService(make_url(database), link, model)
    task = asyncio.create_task(service.run())
    try:
        yield service
    finally:
        task.cancel()
        await asyncio.wait([task], timeout=20)
        assert task.done(), "the agent service did not stop"
        if not task.cancelled() and (error := task.exception()):
            unexpected = error.split(PowerCut)[1] if isinstance(error, BaseExceptionGroup) else error
            if unexpected:
                raise unexpected


@asynccontextmanager
async def api(database: str, link: Link):
    engine = open_engine(make_url(database))
    with engine.begin() as connection:
        create_tables(connection)
    with serving(create_app(Workflows(engine, link))) as url:
        async with Client(base_url=url, timeout=20) as client:
            yield client
    engine.dispose()


@asynccontextmanager
async def serve(database: str, model: ScriptedModel):
    """Run the whole application on this database. Using it again is like restarting the server."""
    link = LocalLink(asyncio.get_running_loop())
    async with agent_service(database, link, model) as service, api(database, link) as client:
        client.service = service
        yield client


@pytest.fixture
def model():
    return ScriptedModel()


@pytest.fixture
async def client(mcp_http, database, model):
    async with serve(database, model) as client:
        yield client
