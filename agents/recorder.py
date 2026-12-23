"""The execution history: every step, agent call and tool call becomes a row in workflow_steps."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.models import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from pydantic_core import to_json
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.db import WorkflowStep

# ADK gives models that cannot combine tools with a fixed answer format this extra
# "tool" to hand in the answer. It is the agent's answer, not a tool call.
ANSWER_TOOL = "set_model_response"


def as_json(value: Any) -> Any:
    """Turn anything a step takes or gives into something PostgreSQL can store as JSON."""
    if isinstance(value, types.Content):
        value = "".join(p.text or "" for p in value.parts or [])
    if isinstance(value, str) and value[:1] in ("{", "["):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    text = to_json(value, serialize_unknown=True).decode()
    return json.loads(text.replace("\\u0000", ""))  # PostgreSQL has no zero character


@dataclass
class Entry:
    id: int
    output: Any = None
    tokens: int = 0


class Recorder:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self._sessions = sessions

    async def begin(self, workflow_id: str, kind: str, name: str, given: Any) -> Entry:
        async with self._sessions.begin() as db:
            step = WorkflowStep(workflow_id=workflow_id, kind=kind, name=name, input=as_json(given))
            db.add(step)
            await db.flush()
            return Entry(step.id)

    async def _end(self, *where: Any, **values: Any) -> None:
        """Close entries that are still open. An entry that was closed before stays as it is."""
        async with self._sessions.begin() as db:
            await db.execute(
                update(WorkflowStep)
                .where(WorkflowStep.status == "running", *where)
                .values(finished_at=func.clock_timestamp(), **values)
                .execution_options(synchronize_session=False)
            )

    async def complete(self, entry: Entry) -> None:
        await self._end(
            WorkflowStep.id == entry.id,
            status="completed",
            output=as_json(entry.output),
            tokens=entry.tokens or None,
        )

    async def fail(self, entry: Entry, error: BaseException | str) -> None:
        text = error if isinstance(error, str) else f"{type(error).__name__}: {error}"
        await self._end(
            WorkflowStep.id == entry.id, status="failed", error=text[:2000], tokens=entry.tokens or None
        )

    async def interrupt_open(self, workflow_id: str) -> None:
        """Close what a stopped process left open."""
        await self._end(WorkflowStep.workflow_id == workflow_id, status="interrupted")

    @asynccontextmanager
    async def record(self, workflow_id: str, name: str, given: Any) -> AsyncIterator[Entry]:
        entry = await self.begin(workflow_id, "step", name, given)
        try:
            yield entry
        except Exception as error:
            await self.fail(entry, error)
            raise
        await self.complete(entry)


class CallLogger(BasePlugin):
    """Hooks into ADK, so that agent and tool calls are logged without any code in the agents.

    A call that is cancelled stays open here. If it took too long, the next try closes it. If the
    whole workflow had to stop, `interrupt_open` does.
    """

    def __init__(self, recorder: Recorder):
        super().__init__(name="call_logger")
        self._recorder = recorder
        self._agents: dict[tuple[str, str], Entry] = {}
        self._tools: dict[str, Entry] = {}

    # ---- agents ------------------------------------------------------------------

    async def before_agent_callback(self, *, agent: BaseAgent, callback_context: CallbackContext) -> None:
        key = (callback_context.session.id, agent.name)
        if earlier := self._agents.pop(key, None):
            await self._recorder.fail(earlier, "No answer in time")
        self._agents[key] = await self._recorder.begin(
            key[0], "agent", agent.name, callback_context.user_content
        )

    async def after_model_callback(
        self, *, callback_context: CallbackContext, llm_response: LlmResponse
    ) -> None:
        entry = self._agents.get((callback_context.session.id, callback_context.agent_name))
        if entry is None or llm_response.partial:
            return
        if llm_response.usage_metadata:
            entry.tokens += llm_response.usage_metadata.total_token_count or 0
        for part in (llm_response.content.parts if llm_response.content else None) or []:
            if part.function_call and part.function_call.name == ANSWER_TOOL:
                entry.output = part.function_call.args
            elif part.text and not part.thought:
                entry.output = part.text

    async def after_agent_callback(self, *, agent: BaseAgent, callback_context: CallbackContext) -> None:
        if asyncio.current_task().cancelling():
            return  # ADK also calls this for an agent that was cancelled
        if entry := self._agents.pop((callback_context.session.id, agent.name), None):
            await self._recorder.complete(entry)

    async def on_agent_error_callback(
        self, *, agent: BaseAgent, callback_context: CallbackContext, error: Exception
    ) -> None:
        if entry := self._agents.pop((callback_context.session.id, agent.name), None):
            await self._recorder.fail(entry, error)

    # ---- tools ---------------------------------------------------------------------

    async def before_tool_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext
    ) -> None:
        if tool.name != ANSWER_TOOL and tool_context.function_call_id:
            self._tools[tool_context.function_call_id] = await self._recorder.begin(
                tool_context.session.id, "tool", tool.name, tool_args
            )

    async def after_tool_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext, result: Any
    ) -> None:
        if entry := self._tools.pop(tool_context.function_call_id or "", None):
            entry.output = result
            if isinstance(result, dict) and (result.get("isError") or result.get("error")):
                await self._recorder.fail(entry, json.dumps(as_json(result)))
            else:
                await self._recorder.complete(entry)

    async def on_tool_error_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext, error: Exception
    ) -> None:
        entry = self._tools.pop(tool_context.function_call_id or "", None)
        if entry and not isinstance(error, asyncio.CancelledError):
            await self._recorder.fail(entry, error)
