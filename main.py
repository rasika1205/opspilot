"""Starts OpsPilot: the API with the web page, and the agents.

With REDIS_URL, the agents run as a service of their own (`python -m agents.service`), and this
starts only the API. Without it, they run in a thread of this process.
"""

import asyncio
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future
from contextlib import contextmanager, nullcontext, suppress
from typing import Any

import waitress
from sqlalchemy import URL, Engine
from sqlalchemy.exc import OperationalError

from backend import db
from backend.api import create_app
from backend.link import Link, LocalLink, RedisLink
from backend.settings import ROOT, first_line, load_settings, start_logging
from backend.workflows import Workflows
from mcp_server.approval import load_secret

logger = logging.getLogger("opspilot")

STOP_SECONDS = 10  # a database that is gone must not keep the server from stopping


def prepare_database(engine: Engine, seconds: float = 300) -> None:
    """Create the tables that are missing. The database gets some time: on the very first start,
    Kubernetes may still be downloading its image.
    """
    deadline = time.monotonic() + seconds
    while True:
        try:
            with engine.begin() as connection:
                return db.create_tables(connection)
        except OperationalError as error:
            if time.monotonic() > deadline:
                sys.exit(f"The database does not answer: {error.orig}")
            logger.warning("The database does not answer (%s). Trying again.", first_line(error))
            time.sleep(2)


@contextmanager
def agents_in_a_thread(url: URL, model: Any = None) -> Iterator[Link]:
    """Run the agent service next to the API, with an event loop of its own."""
    started: Future[tuple[Link, asyncio.AbstractEventLoop, asyncio.Task[None]]] = Future()

    async def run() -> None:
        loop, task = asyncio.get_running_loop(), asyncio.current_task()
        link = LocalLink(loop)
        started.set_result((link, loop, task))
        # Importing ADK takes seconds. The page does not have to wait for that.
        from agents.service import AgentService

        await AgentService(url, link, model).run()

    def work() -> None:
        with suppress(asyncio.CancelledError):
            asyncio.run(run())

    thread = threading.Thread(target=work, name="agents", daemon=True)
    thread.start()
    link, loop, task = started.result()
    try:
        yield link
    finally:
        with suppress(RuntimeError):  # it has already stopped
            loop.call_soon_threadsafe(task.cancel)
        thread.join(STOP_SECONDS)


def main(model: Any = None) -> None:
    """Tests pass a scripted model."""
    load_settings()
    start_logging()
    redis_url = os.getenv("REDIS_URL")
    if not redis_url and not os.getenv("MCP_SERVER_URL"):
        load_secret(ROOT / ".data" / "approval-secret")  # the MCP server is started from here and inherits it
    elif not os.getenv("APPROVAL_SECRET"):
        sys.exit("Set APPROVAL_SECRET. The MCP server needs the same one to recognise approved actions.")

    # Docker and Kubernetes stop a container with this signal.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit())
    url = db.database_url()
    engine = db.open_engine(url)
    prepare_database(engine)
    agents = nullcontext(RedisLink(redis_url)) if redis_url else agents_in_a_thread(url, model)
    with agents as link:
        waitress.serve(
            create_app(Workflows(engine, link)),
            host=os.getenv("OPSPILOT_HOST", "127.0.0.1"),
            port=int(os.getenv("OPSPILOT_PORT", "8100")),
            threads=8,
            max_request_body_size=500_000,  # bytes; the default is 1 GB, and it would save all of it first
            ident=None,
        )
    engine.dispose()


if __name__ == "__main__":
    main()
