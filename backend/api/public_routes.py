"""Manual-only public API. All mutations recheck ownership at execution."""

import json
import re
from typing import TypeVar

from fastapi import APIRouter, Request, Response
from pydantic import TypeAdapter, ValidationError

from backend.engine.models import ActionResult, ActionStatus, Definition

from .access import PublicSessions
from .public_limits import PublicFailure
from .public_schemas import (
    TOKEN_PATTERN, TOKEN_PREFIX, CreatedGame, EmptyRequest, OperationID,
    PublicActionRequest, PublicGame, SessionID, TokenGrant,
)


router = APIRouter(prefix="/api/v1")
MAX_BODY_BYTES = 16 * 1024
SESSION_ID = TypeAdapter(SessionID)
OPERATION_ID = TypeAdapter(OperationID)
Body = TypeVar("Body", bound=Definition)


def unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON fields.")
    return fields


async def read_body(request: Request, schema: type[Body]) -> Body:
    types = request.headers.getlist("content-type")
    if len(types) != 1 or not re.fullmatch(
        r"application/json(?:\s*;\s*charset\s*=\s*utf-8)?", types[0].strip(), re.IGNORECASE
    ):
        raise PublicFailure(415, "unsupported_media_type")
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > MAX_BODY_BYTES:
            raise PublicFailure(413, "body_too_large")
        content.extend(chunk)
    try:
        data = json.loads(content.decode("utf-8"), object_pairs_hook=unique_fields)
        return schema.model_validate(data)
    except (ValueError, RecursionError):
        raise PublicFailure(422, "invalid_request") from None


async def require_no_body(request: Request) -> None:
    async for chunk in request.stream():
        if chunk:
            raise PublicFailure(422, "invalid_request")


def identity(request: Request, session_id: str) -> tuple[PublicSessions, str]:
    headers = request.headers.getlist("authorization")
    if len(headers) != 1 or not headers[0].startswith("Bearer "):
        raise PublicFailure(401, "access_invalid")
    token = headers[0][7:]
    if not re.fullmatch(TOKEN_PATTERN, token):
        raise PublicFailure(401, "access_invalid")
    try:
        SESSION_ID.validate_python(session_id)
    except ValidationError:
        raise PublicFailure(401, "access_invalid") from None
    sessions = request.app.state.sessions
    # Count authenticated traffic before parsing, then recheck ownership after any await.
    if request.method != "DELETE":
        with sessions.authorize(session_id, token):
            pass
    return sessions, token


def run_version(request: Request) -> int:
    values = request.headers.getlist("x-run-version")
    if len(values) != 1 or not re.fullmatch(r"[1-9][0-9]{0,15}", values[0]):
        raise PublicFailure(422, "invalid_request")
    return int(values[0])


def restart_id(request: Request) -> str:
    values = request.headers.getlist("idempotency-key")
    if len(values) != 1 or TOKEN_PREFIX in values[0]:
        raise PublicFailure(422, "invalid_request")
    try:
        return OPERATION_ID.validate_python(values[0])
    except ValidationError:
        raise PublicFailure(422, "invalid_request") from None


@router.post("/games", status_code=201)
async def create_game(request: Request) -> CreatedGame:
    sessions = request.app.state.sessions
    sessions.admit_creation(request.app.state.request_source(request))
    await read_body(request, EmptyRequest)
    return sessions.create_admitted()


@router.get("/games/{session_id}")
async def get_game(session_id: str, request: Request) -> PublicGame:
    sessions, token = identity(request, session_id)
    await require_no_body(request)
    with sessions.authorize(session_id, token, count_request=False) as session:
        return session.view()


@router.post("/games/{session_id}/actions")
async def submit_action(session_id: str, request: Request, response: Response) -> ActionResult:
    sessions, token = identity(request, session_id)
    payload = await read_body(request, PublicActionRequest)
    with sessions.authorize(session_id, token, count_request=False) as session:
        result = session.submit(run_version(request), payload)
    if result.status == ActionStatus.REJECTED:
        response.status_code = 409
    return result


@router.post("/games/{session_id}/restart")
async def restart_game(session_id: str, request: Request) -> PublicGame:
    sessions, token = identity(request, session_id)
    await read_body(request, EmptyRequest)
    with sessions.authorize(session_id, token, count_request=False) as session:
        return session.restart(run_version(request), restart_id(request))


@router.post("/games/{session_id}/access/renew")
async def renew_access(session_id: str, request: Request) -> TokenGrant:
    sessions, token = identity(request, session_id)
    await read_body(request, EmptyRequest)
    return sessions.renew(session_id, token, count_request=False)


@router.delete("/games/{session_id}", status_code=204)
async def terminate_game(session_id: str, request: Request) -> Response:
    sessions, token = identity(request, session_id)
    await require_no_body(request)
    sessions.terminate(session_id, token)
    return Response(status_code=204)
