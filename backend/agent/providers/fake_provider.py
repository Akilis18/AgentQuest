from ..models import AgentContext, AgentDecision
from ..provider import DecisionError
from ..validator import validate_proposal


class FakeProvider:
    def __init__(self, response: str | None = None, *, error: DecisionError | None = None):
        self._response = response
        self._error = error

    def generate_decision(self, context: AgentContext) -> AgentDecision:
        if self._error is not None:
            raise self._error
        proposal = validate_proposal(self._response)
        return AgentDecision(**proposal.model_dump(), provider="fake", model="fixture")
