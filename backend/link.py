"""The link between the API and the agent service.

The work itself is in PostgreSQL: a workflow with the status "running" or "executing" needs the
agent service. The link only says "look now", so that nobody has to wait, and tells the API which
agent services are there. Whatever is in it may get lost at any time, because the agent service
also looks for work without being asked. So Redis can be restarted or emptied whenever you like.
"""

import asyncio
import json
import logging
import os
import socket
import time
from contextlib import suppress
from typing import Any, Protocol

import redis
import redis.asyncio

logger = logging.getLogger("opspilot")

State = dict[str, Any]  # what an agent service says about itself
EXPIRES = 20  # seconds without a report until an agent service counts as gone
PAUSE = 5  # seconds between two looks for work while Redis does not answer


class Link(Protocol):
    def wake(self, workflow_id: str) -> None:
        """For the API: this workflow has to move on."""

    def agents(self) -> list[State] | None:
        """For the API: the agent services that are there. None if nobody can tell."""

    async def wait(self, seconds: float) -> None:
        """For the agent service: come back when there is something to do, or after this time."""

    async def report(self, state: State) -> None:
        """For the agent service: say "I am here", again and again."""


class LocalLink:
    """The API and the agents run in the same process, the agents in this event loop."""

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop
        self._work = asyncio.Event()
        self._state: State = {}
        self._expires = 0.0

    def wake(self, workflow_id: str) -> None:
        with suppress(RuntimeError):  # the loop is closed because everything is about to stop
            self._loop.call_soon_threadsafe(self._work.set)

    def agents(self) -> list[State] | None:
        return [self._state] if time.monotonic() < self._expires else []

    async def wait(self, seconds: float) -> None:
        with suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                await self._work.wait()
        self._work.clear()

    async def report(self, state: State) -> None:
        self._state, self._expires = state, time.monotonic() + EXPIRES


class RedisLink:
    """The agent service runs on its own, perhaps more than once, and all of them reach one Redis."""

    WORK = "opspilot:work"  # a list: every entry wakes one agent service
    AGENTS = "opspilot:agents:"  # one key for each agent service, which disappears by itself

    def __init__(self, url: str):
        shared = {"decode_responses": True, "socket_connect_timeout": 2}
        self._api = redis.Redis.from_url(url, socket_timeout=2, **shared)
        self._service = redis.asyncio.Redis.from_url(url, socket_timeout=None, **shared)
        self._name = f"{socket.gethostname()}-{os.getpid()}"
        self._answers = True

    def wake(self, workflow_id: str) -> None:
        try:
            self._api.lpush(self.WORK, workflow_id)
        except redis.RedisError as error:
            logger.warning("Redis does not answer (%s). %s has to wait a little.", error, workflow_id)

    def agents(self) -> list[State] | None:
        try:
            keys = list(self._api.scan_iter(f"{self.AGENTS}*"))
            found = self._api.mget(keys) if keys else []
        except redis.RedisError:
            return None
        return [json.loads(state) for state in found if state]

    async def wait(self, seconds: float) -> None:
        try:
            # The client's own limit for an answer is off, because it would cut this short.
            async with asyncio.timeout(seconds + 5):
                await self._service.brpop([self.WORK], timeout=seconds)
        except (redis.RedisError, TimeoutError) as error:
            self._note(error)
            await asyncio.sleep(min(seconds, PAUSE))
        else:
            self._note(None)

    async def report(self, state: State) -> None:
        with suppress(redis.RedisError, TimeoutError):
            async with asyncio.timeout(5):
                await self._service.set(f"{self.AGENTS}{self._name}", json.dumps(state), ex=EXPIRES)

    def _note(self, error: Exception | None) -> None:
        """Write to the log when Redis goes away and when it is back, and not every few seconds."""
        if error and self._answers:
            logger.warning("Redis does not answer (%s). Looking for work every few seconds instead.", error)
        elif not error and not self._answers:
            logger.info("Redis is back.")
        self._answers = error is None
