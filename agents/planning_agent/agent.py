"""Planning Agent: estimates impact and effort. Plain Python does the sorting. It has no tools."""

from google.adk.agents import LlmAgent
from google.adk.models import BaseLlm

from agents.common import UNTRUSTED, leave_room, make_model, require_answer
from backend.schemas import Estimates

INSTRUCTION = f"""You estimate issues for a sprint. You get candidate issues as JSON, with the person's
constraints and, sometimes, comments they made on earlier plans and problems a reviewer found.

estimates has one entry for every candidate:
- issue_number
- severity, 1 to 5: how much it hurts the people who use the app.
- effort, 1 to 5: how much work the fix probably is.
- reason: one sentence, based only on the issue text.
- leave_out: normally empty. Fill it in only if one of the person's constraints clearly rules this issue
  out, and name that constraint.

Fix every problem the reviewer listed. Do not rank the issues and do not leave any out of your answer.

{UNTRUSTED}"""


def create(model: BaseLlm | None = None) -> LlmAgent:
    return LlmAgent(
        name="planning_agent",
        model=model or make_model(),
        instruction=INSTRUCTION,
        output_schema=Estimates,
        include_contents="none",
        before_model_callback=leave_room,
        after_model_callback=require_answer,
    )


root_agent = create()
