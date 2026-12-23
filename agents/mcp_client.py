"""Calls our MCP server from plain Python, for the steps that need no model."""

import asyncio
import os
import random
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta
from typing import Any, TypeVar

import anyio
import httpx
from mcp import ClientSession, McpError
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CONNECTION_CLOSED
from pydantic import AnyUrl

from agents.common import stdio_server

T = TypeVar("T")
CALL_TIMEOUT = timedelta(seconds=120)  # longer than the server's own retries
ATTEMPTS = 3
RETRY_DELAY = 1.0

TIMED_OUT = 408
CONNECTION_ERRORS = (OSError, httpx.HTTPError, anyio.ClosedResourceError, anyio.BrokenResourceError)


class ToolFailed(Exception):
    """The server answered with an error, or not at all. Trying again right now would not help."""


class McpUnavailable(Exception):
    """The MCP server could not be reached."""


class _ConnectionLost(Exception):
    pass


class GitHubMcp:
    def __init__(self, session: ClientSession):
        self._session = session

    async def call(self, tool: str, **arguments: Any) -> Any:
        with _clear_errors():
            result = await self._session.call_tool(tool, arguments, read_timeout_seconds=CALL_TIMEOUT)
        if result.isError:
            raise ToolFailed(result.content[0].text if result.content else f"{tool} failed.")
        data = result.structuredContent or {}
        return data["result"] if set(data) == {"result"} else data

    async def read(self, uri: str) -> str:
        with _clear_errors():
            async with asyncio.timeout(CALL_TIMEOUT.total_seconds()):
                return (await self._session.read_resource(AnyUrl(uri))).contents[0].text


@contextmanager
def _clear_errors() -> Iterator[None]:
    """Tell a lost connection, which is worth another try, from an answer that is an error."""
    try:
        yield
    except TimeoutError as error:
        raise ToolFailed("The MCP server did not answer in time.") from error
    except McpError as error:
        if error.error.code == CONNECTION_CLOSED:
            raise _ConnectionLost(error.error.message) from error
        if error.error.code == TIMED_OUT:
            raise ToolFailed("The MCP server did not answer in time.") from error
        raise ToolFailed(error.error.message) from error


@asynccontextmanager
async def _connect() -> AsyncIterator[GitHubMcp]:
    url = os.getenv("MCP_SERVER_URL")
    transport = streamable_http_client(url) if url else stdio_client(stdio_server())
    async with transport as streams, ClientSession(streams[0], streams[1]) as session:
        with _clear_errors():
            await session.initialize()
        yield GitHubMcp(session)


def _causes(error: BaseException) -> list[BaseException]:
    """The MCP client wraps errors in exception groups. Unpack them."""
    if isinstance(error, BaseExceptionGroup):
        return [cause for inner in error.exceptions for cause in _causes(inner)]
    return [error]


async def with_github(work: Callable[[GitHubMcp], Awaitable[T]]) -> T:
    """Run `work` with a connection, and again on a new one if the connection breaks.

    `work` can run more than once, so it must be safe to repeat. Reads are, and
    create_github_issue is because of its idempotency key.
    """
    for attempt in range(ATTEMPTS):
        try:
            async with _connect() as github:
                return await work(github)
        except Exception as error:
            causes = _causes(error)
            for cause in causes:
                if not isinstance(cause, (*CONNECTION_ERRORS, _ConnectionLost)):
                    raise cause from None
            if attempt == ATTEMPTS - 1:
                name = type(causes[0]).__name__.lstrip("_")
                raise McpUnavailable(f"The MCP server could not be reached ({name}).") from error
            await asyncio.sleep(RETRY_DELAY * 2**attempt * random.uniform(0.8, 1.2))
    raise AssertionError("unreachable")
