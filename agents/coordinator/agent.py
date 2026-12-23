"""Coordinator: turns a request in plain words into a structured one. It has no tools."""

from google.adk.agents import LlmAgent
from google.adk.models import BaseLlm

from agents.common import leave_room, make_model, require_answer
from backend.schemas import SprintRequest

INSTRUCTION = """You are the coordinator of OpsPilot, which plans sprints for one GitHub repository.
Read the person's request and fill in the fields.

- intent: "sprint_planning" if they want issues analysed, prioritised, checked for duplicates, or planned.
  Otherwise "unsupported".
- capacity: the most issues they want in the sprint. Use 5 if they give no number.
- focus: "bugs" or "features" only if they clearly want only those. Otherwise "everything".
- constraints: any other limits, one per entry, in their words. Do not repeat the capacity or the focus,
  and do not invent any.
- note: one short sentence that says what you will do, or why you cannot."""


def create(model: BaseLlm | None = None) -> LlmAgent:
    return LlmAgent(
        name="coordinator",
        model=model or make_model(),
        instruction=INSTRUCTION,
        output_schema=SprintRequest,
        include_contents="none",
        before_model_callback=leave_room,
        after_model_callback=require_answer,
    )


root_agent = create()
