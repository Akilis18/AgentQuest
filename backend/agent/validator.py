import json
from typing import Any, NoReturn

from pydantic import ValidationError

from .models import Proposal
from .provider import DecisionError, ErrorKind


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(value: str) -> NoReturn:
    raise ValueError("Non-JSON constant")


def validate_proposal(content: str | None) -> Proposal:
    if content is None or not content.strip():
        raise DecisionError(ErrorKind.EMPTY_RESPONSE, "The model returned no proposal.")
    try:
        data = json.loads(content, object_pairs_hook=_unique_keys, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise DecisionError(ErrorKind.MALFORMED_JSON, "The model returned malformed JSON.") from None
    try:
        return Proposal.model_validate(data)
    except ValidationError:
        raise DecisionError(
            ErrorKind.SCHEMA_VALIDATION, "The model output did not match the decision schema."
        ) from None


def response_schema() -> dict[str, Any]:
    """Project the canonical proposal onto Groq's documented strict-schema subset."""
    def adapt(value: Any) -> Any:
        if isinstance(value, list):
            return [adapt(entry) for entry in value]
        if not isinstance(value, dict):
            return value
        # Pydantic represents Coordinate as a tuple of two identical schemas.
        # Groq receives a homogeneous array. Canonical validation enforces length.
        result = {}
        for key, entry in value.items():
            if key in {"discriminator", "title", "pattern", "minLength", "maxLength",
                       "minItems", "maxItems", "minimum"}:
                continue
            if key == "prefixItems":
                result["items"] = adapt(entry[0])
            elif key == "oneOf":
                result["anyOf"] = adapt(entry)
            elif key == "const":
                result["enum"] = [entry]
            else:
                result[key] = adapt(entry)
        return result

    return adapt(Proposal.model_json_schema())
