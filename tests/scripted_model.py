"""A model that follows a script, so tests are fast, free and always the same."""

from collections.abc import AsyncGenerator
from typing import Any

from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.genai import types
from pydantic import BaseModel, PrivateAttr

import agents.coordinator.agent as coordinator
import agents.issue_agent.agent as issue_agent
import agents.planning_agent.agent as planning_agent
import agents.review_agent.agent as review_agent
from backend.schemas import (
    Estimate,
    Estimates,
    IssueFinding,
    IssueFindings,
    ReviewResult,
    SprintRequest,
)


def tool_call(name: str, **arguments: Any) -> types.Part:
    return types.Part(function_call=types.FunctionCall(name=name, args=arguments))


INSTRUCTIONS = {
    "coordinator": coordinator.INSTRUCTION,
    "issue_agent": issue_agent.INSTRUCTION,
    "planning_agent": planning_agent.INSTRUCTION,
    "review_agent": review_agent.INSTRUCTION,
}

# What a good model answers for the issues in tests/data/sandbox.json.
CATEGORIES = {2: "critical", 8: "critical", 6: "feature", 11: "feature", 10: "other"}
SEVERITY = {1: (4, 2), 2: (5, 3), 3: (4, 3), 4: (3, 2), 5: (1, 1), 8: (5, 3)}

GOOD = {
    "coordinator": [
        SprintRequest(intent="sprint_planning", capacity=5, focus="everything", note="I will plan a sprint.")
    ],
    "issue_agent": [
        tool_call("search_repository", query="login"),
        IssueFindings(
            findings=[
                IssueFinding(
                    issue_number=n,
                    problem="The app crashes while it starts" if n in (3, 9) else f"Problem {n}",
                    most_alike={1: None, 9: 3}.get(n, 1),
                    same_problem={1: None, 9: "yes"}.get(n, "no"),
                    category=CATEGORIES.get(n, "bug"),
                    needs_info=n == 10,
                )
                for n in range(1, 12)
                if n != 7
            ]
        ),
    ],
    "planning_agent": [
        Estimates(
            estimates=[
                Estimate(issue_number=n, severity=s, effort=e, reason=f"Reason for {n}")
                for n, (s, e) in SEVERITY.items()
            ]
        )
    ],
    "review_agent": [ReviewResult(passed=True)],
}


class ScriptedModel(BaseLlm):
    """Gives each agent the next answer from its list. The last answer repeats.

    An answer is a schema object, a plain text, a tool call, or an exception to raise. Like the real
    model, an agent that has tools hands in its schema object through the tool that ADK adds for it.
    """

    model: str = "scripted"
    _script: dict[str, list[Any]] = PrivateAttr()
    _requests: list[tuple[str, LlmRequest]] = PrivateAttr(default_factory=list)

    def __init__(self, **script: list[Any]):
        super().__init__()
        self._script = {name: list(answers) for name, answers in (GOOD | script).items()}

    def calls(self, agent: str) -> list[LlmRequest]:
        return [request for name, request in self._requests if name == agent]

    def text_given_to(self, agent: str, call: int = -1) -> str:
        parts = [p for c in self.calls(agent)[call].contents for p in c.parts or []]
        return "\n".join(p.text for p in parts if p.text)

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        given = str(llm_request.config.system_instruction)
        agent = next(name for name, instruction in INSTRUCTIONS.items() if instruction in given)
        self._requests.append((agent, llm_request))
        answers = self._script[agent]
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, BaseModel) and not isinstance(answer, types.Part):
            offered = [f.name for t in llm_request.config.tools or [] for f in t.function_declarations or []]
            if "set_model_response" in offered:
                answer = tool_call("set_model_response", **answer.model_dump())
            else:
                answer = answer.model_dump_json()
        part = answer if isinstance(answer, types.Part) else types.Part(text=answer)
        yield LlmResponse(
            content=types.Content(role="model", parts=[part]),
            usage_metadata=types.GenerateContentResponseUsageMetadata(total_token_count=100),
        )
