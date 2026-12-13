"""HTTP envelopes around the shared action and public observation models."""

from typing import Annotated, Literal

from pydantic import BaseModel, StringConstraints

from backend.engine.models import Definition, Identifier, NonNegativeInt
from backend.engine.observations import Observation


class GameResponse(BaseModel):
    session_id: str
    observation: Observation


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"


class ErrorResponse(BaseModel):
    detail: str


class AgentStepRequest(Definition):
    operation_id: Annotated[Identifier, StringConstraints(max_length=128)]
    expected_turn: NonNegativeInt
    objective: Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=500)]
