"""The Claude clients and models the agent uses."""

from anthropic import AsyncAnthropic

from offline_commerce.config import settings

# Someone is waiting on the line, so the first word has to come quickly.
CALL_MODEL = "claude-haiku-5-5"
# Nobody is waiting on these, so accuracy wins.
TEXT_MODEL = REVIEW_MODEL = "claude-opus-5-6"


def client(**options: float) -> AsyncAnthropic:
    return AsyncAnthropic(api_key=settings.anthropic_api_key.get_secret_value(), **options)
