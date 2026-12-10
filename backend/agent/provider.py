from enum import StrEnum
from typing import Protocol

from .models import AgentContext, AgentDecision


class ErrorKind(StrEnum):
    MISSING_CREDENTIALS = "missing_credentials"
    CONFIGURATION = "configuration"
    TIMEOUT = "timeout"
    RATE_LIMIT = "rate_limit"
    SERVICE = "service"
    EMPTY_RESPONSE = "empty_response"
    MALFORMED_JSON = "malformed_json"
    SCHEMA_VALIDATION = "schema_validation"


class DecisionError(Exception):
    def __init__(self, kind: ErrorKind, message: str):
        self.kind = kind
        super().__init__(message)


class DecisionProvider(Protocol):
    def generate_decision(self, context: AgentContext) -> AgentDecision:
        """Propose one action using public information without executing it."""
