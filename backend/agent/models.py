from typing import Annotated

from pydantic import Field, StringConstraints, TypeAdapter

from backend.engine.models import Action, ActionResult, Definition, NonNegativeInt
from backend.engine.observations import Observation


class AgentContext(Definition):
    objective: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    observation: Observation
    last_action_result: ActionResult | None = None

    @property
    def action_schema(self) -> dict:
        return TypeAdapter(Action).json_schema()


class Proposal(Definition):
    action: Action
    explanation: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]


class TokenUsage(Definition):
    prompt_tokens: NonNegativeInt | None = None
    completion_tokens: NonNegativeInt | None = None
    total_tokens: NonNegativeInt | None = None


class AgentDecision(Proposal):
    provider: str
    model: str
    usage: TokenUsage | None = None
    latency_ms: Annotated[float, Field(ge=0)] | None = None
