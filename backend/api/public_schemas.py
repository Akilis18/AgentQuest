"""Versioned public contracts. Agent and credential models are schema-only in DEP-C1."""

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import Field, SecretStr, StringConstraints, field_validator, model_validator

from backend.agent.models import AgentTurnResult
from backend.engine.models import ActionRequest, Definition, NonNegativeInt, PositiveInt
from backend.engine.observations import Observation

from .schemas import AgentStepRequest


TOKEN_PREFIX = "aq1_"
TOKEN_PATTERN = r"^aq1_[A-Za-z0-9_-]{43}$"
SessionID = Annotated[str, StringConstraints(
    pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)]
OperationID = Annotated[str, StringConstraints(
    strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
)]
ModelName = Literal["openai/gpt-oss-20b"]


class EmptyRequest(Definition):
    """Creation, restart and renewal accept only an empty JSON object."""


class PublicError(Definition):
    code: str
    message: str
    retry_after: PositiveInt | None = None


class PublicGame(Definition):
    session_id: SessionID
    run_version: PositiveInt
    observation: Observation


class TokenGrant(Definition):
    access_token: Annotated[str, StringConstraints(pattern=TOKEN_PATTERN)] = Field(repr=False)
    expires_at: datetime


class AgentSettings(Definition):
    provider: Literal["groq"] = "groq"
    model: ModelName = "openai/gpt-oss-20b"
    memory_enabled: bool = Field(default=False, strict=True)
    planning_enabled: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def require_memory_for_planning(self) -> Self:
        if self.planning_enabled and not self.memory_enabled:
            raise ValueError("Planning requires memory.")
        return self


class AgentSettingsUpdate(Definition):
    """Validate a partial update against current settings before accepting it."""

    model: ModelName | None = None
    memory_enabled: bool | None = Field(default=None, strict=True)
    planning_enabled: bool | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def require_changes(self) -> Self:
        if not self.model_fields_set or any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Provide at least one non-null setting.")
        if self.memory_enabled is False and self.planning_enabled is True:
            raise ValueError("Planning requires memory.")
        return self

    def apply(self, current: AgentSettings) -> AgentSettings:
        return AgentSettings.model_validate(current.model_dump() | self.model_dump(exclude_unset=True))


class PublicAgentSettings(AgentSettings):
    settings_version: PositiveInt = 1
    allowed_models: tuple[ModelName, ...] = ("openai/gpt-oss-20b",)
    credential_state: Literal[
        "disconnected", "connected_unverified", "connected", "expired", "rejected"
    ] = "disconnected"
    credential_expires_at: datetime | None = None
    attempts_remaining: NonNegativeInt = 30
    attempts_per_minute: PositiveInt = 4
    max_output_tokens: PositiveInt = 500
    timeout_seconds: PositiveInt = 30


class CreatedGame(PublicGame, TokenGrant):
    settings: PublicAgentSettings


class PublicActionRequest(ActionRequest):
    request_id: OperationID

    @model_validator(mode="after")
    def bound_identifiers(self) -> Self:
        for value in (self.request_id, getattr(self.action, "item_id", None),
                      getattr(self.action, "target", None)):
            if isinstance(value, str) and (len(value) > 128 or TOKEN_PREFIX in value
                                          or not value.isascii() or not value.isprintable()):
                raise ValueError("Invalid public identifier.")
        return self


class CredentialRequest(Definition):
    provider: Literal["groq"]
    api_key: SecretStr = Field(repr=False)

    @field_validator("api_key")
    @classmethod
    def validate_key(cls, value: SecretStr) -> SecretStr:
        key = value.get_secret_value()
        if not 1 <= len(key) <= 512 or not key.isascii() or not key.isprintable() or " " in key:
            raise ValueError("Invalid credential.")
        return value


class DisconnectResult(Definition):
    credential_state: Literal["disconnected"]
    settings_version: PositiveInt
    pending_call: bool


class PublicAgentStepRequest(AgentStepRequest):
    operation_id: OperationID

    @model_validator(mode="after")
    def exclude_session_tokens(self) -> Self:
        if TOKEN_PREFIX in self.operation_id or TOKEN_PREFIX in self.objective:
            raise ValueError("Invalid Agent input.")
        return self


# The future endpoint returns the existing canonical Agent result.
PublicAgentStepResult = AgentTurnResult
