from enum import StrEnum
from typing import Annotated

from pydantic import Field, StringConstraints, TypeAdapter

from backend.engine.models import Action, ActionResult, Definition, NonNegativeInt
from backend.engine.observations import Observation

from .memory import MemorySummary
from .planning import PlanSummary


class AgentContext(Definition):
    objective: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    observation: Observation
    last_action_result: ActionResult | None = None
    memory: MemorySummary | None = None
    plan: PlanSummary | None = None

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


class AgentTurnOutcome(StrEnum):
    APPLIED = "applied"
    BLOCKED = "blocked"
    REJECTED = "rejected"
    UNKNOWN_SESSION = "unknown_session"
    TERMINAL = "terminal"
    STALE = "stale"
    INVALID_OBJECTIVE = "invalid_objective"
    INVALID_DECISION = "invalid_decision"
    PROVIDER_FAILURE = "provider_failure"


class AgentTurnError(Definition):
    code: str
    message: str


class AgentTurnResult(Definition):
    session_id: str
    outcome: AgentTurnOutcome
    observed_turn: NonNegativeInt | None = None
    resulting_turn: NonNegativeInt | None = None
    decision: AgentDecision | None = None
    execution: ActionResult | None = None
    observation: Observation | None = None
    error: AgentTurnError | None = None
    plan: PlanSummary | None = None
