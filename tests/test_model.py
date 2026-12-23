"""What the real model class adds to LiteLLM. No model is called here."""

import os
import subprocess
import sys
from unittest.mock import patch

import litellm
import pytest
from google.adk.models import LlmRequest
from google.adk.models.lite_llm import LiteLlm

from agents.common import Model, ModelLimit, missing_settings
from backend.settings import ROOT, load_settings


@pytest.mark.parametrize(
    ("answer", "shown"),
    [
        (
            "tokens per day (TPD): Limit 200000, Used 197954. Please try again in 11m1.824s.",
            "about 12 minutes",
        ),
        ("tokens per day. Please try again in 2h3m0.5s.", "about 3 hours"),
        ("Request too large for model `x`: Limit 8000, Requested 12077", "too much text"),
        ("tokens per minute (TPM): Limit 8000. Please try again in 1m3.4875s.", None),
        ("tokens per minute (TPM): Limit 8000. Please try again in 322.499999ms.", None),
        ("tokens per minute (TPM): Limit 8000. Please try again in 499ms.", None),
        ("Slow down", None),
    ],
)
async def test_only_short_limits_are_worth_another_try(monkeypatch, answer, shown):
    """The workflow tries again after a RateLimitError, but not after a ModelLimit."""

    async def refuse(self, llm_request, stream=False):
        raise litellm.RateLimitError(answer, llm_provider="groq", model="x")
        yield

    monkeypatch.setattr(LiteLlm, "generate_content_async", refuse)
    with pytest.raises(ModelLimit if shown else litellm.RateLimitError) as caught:
        async for _ in Model(model="groq/x").generate_content_async(LlmRequest()):
            pass
    assert not shown or shown in str(caught.value)


def test_the_example_settings_have_to_be_filled_in():
    needed = ["GITHUB_TOKEN", "GITHUB_REPO", "GROQ_API_KEY"]
    with patch.dict(os.environ):
        for name in [*needed, "OPSPILOT_MODEL", "MCP_SERVER_URL"]:
            os.environ.pop(name, None)
        load_settings(ROOT / ".env.example")
        assert missing_settings() == needed
        assert os.environ["OPSPILOT_MODEL"] == "groq/openai/gpt-oss-120b"


def test_litellm_does_not_read_the_settings_again():
    """By default it does so when it is imported, and brings back the lines without a value."""
    code = "import agents.common, dotenv; dotenv.load_dotenv = lambda **_: print('read'); import litellm"
    env = {name: value for name, value in os.environ.items() if not name.startswith("LITELLM_")}
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)
    assert (done.returncode, done.stdout) == (0, ""), done.stderr
