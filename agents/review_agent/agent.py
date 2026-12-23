"""Review Agent: checks a finished plan against what the person asked for."""

from google.adk.agents import LlmAgent
from google.adk.models import BaseLlm

from agents.common import UNTRUSTED, github_tools, leave_room, make_model, require_answer
from backend.schemas import ReviewResult

INSTRUCTION = f"""You review a sprint plan before a person sees it. As JSON you get the person's constraints,
the plan, the issues that were left out for a constraint, and the texts of all these issues.

Report a problem only if:
- an issue in the plan breaks one of the constraints, or
- a reason claims something the issue text does not say, or
- an issue was left out for a constraint that does not apply to it.

The program itself takes care of the size, the order, duplicates and vague issues. The repository can have
more issues than you see here: that is no problem. Matters of taste are not problems either.

Use get_pull_request_details only if a reason depends on what a pull request changes.
passed is true exactly when problems is empty. Write each problem as one sentence that names the issue number.

{UNTRUSTED}"""


def create(model: BaseLlm | None = None) -> LlmAgent:
    return LlmAgent(
        name="review_agent",
        model=model or make_model(),
        instruction=INSTRUCTION,
        output_schema=ReviewResult,
        include_contents="none",
        before_model_callback=leave_room,
        after_model_callback=require_answer,
        tools=[github_tools("get_pull_request_details")],
    )


root_agent = create()
