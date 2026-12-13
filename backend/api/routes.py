"""REST routes for the deterministic game."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from backend.agent.controller import execute_agent_turn
from backend.agent.factory import create_provider
from backend.agent.models import AgentContext, AgentDecision, AgentTurnResult
from backend.agent.provider import DecisionProvider
from backend.baseline import BaselineRun
from backend.engine.models import ActionRequest, ActionResult, ActionStatus
from backend.engine.session import GameSession, GameSessions

from .schemas import AgentStepRequest, ErrorResponse, GameResponse, HealthResponse


router = APIRouter(prefix="/api")
NOT_FOUND = {404: {"model": ErrorResponse, "description": "Unknown game session"}}


def _sessions(request: Request) -> GameSessions:
    return request.app.state.games


def _session(session_id: str, games: Annotated[GameSessions, Depends(_sessions)]) -> GameSession:
    session = games.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Game session not found.")
    return session


Session = Annotated[GameSession, Depends(_session)]


class ConfiguredProvider:
    def generate_decision(self, context: AgentContext) -> AgentDecision:
        return create_provider().generate_decision(context)


def agent_provider() -> DecisionProvider:
    return ConfiguredProvider()


@router.get("/health")
def health() -> HealthResponse:
    return HealthResponse()


@router.post("/games", status_code=status.HTTP_201_CREATED)
def create_game(games: Annotated[GameSessions, Depends(_sessions)]) -> GameResponse:
    session_id, session = games.create()
    return GameResponse(session_id=session_id, observation=session.observation())


@router.get("/games/{session_id}", responses=NOT_FOUND)
def get_game(session_id: str, session: Session) -> GameResponse:
    return GameResponse(session_id=session_id, observation=session.observation())


@router.post(
    "/games/{session_id}/actions",
    responses={**NOT_FOUND, 409: {"model": ActionResult, "description": "Action rejected"}},
)
def submit_action(session_id: str, action: ActionRequest, session: Session, response: Response, request: Request) -> ActionResult:
    if request.app.state.baselines.get(session_id):
        raise HTTPException(409, "baseline_agent_steps_only")
    result = session.submit(action)
    if result.status == ActionStatus.REJECTED:
        response.status_code = status.HTTP_409_CONFLICT
    return result


@router.post("/games/{session_id}/restart", responses=NOT_FOUND)
def restart_game(session_id: str, session: Session, request: Request) -> GameResponse:
    if request.app.state.baselines.get(session_id):
        raise HTTPException(409, "baseline_requires_fresh_session")
    return GameResponse(session_id=session_id, observation=session.restart())


@router.post(
    "/games/{session_id}/agent/step",
    dependencies=[Depends(_session)],
    responses={**NOT_FOUND, 409: {"model": ErrorResponse, "description": "Agent operation conflict"}},
)
def agent_step(
    session_id: str, step: AgentStepRequest, request: Request,
    provider: Annotated[DecisionProvider, Depends(agent_provider)],
) -> AgentTurnResult:
    run = request.app.state.baselines.get(session_id)
    if run is not None:
        if step.objective != run.header["protocol"]["objective"]:
            raise HTTPException(409, "baseline_objective_locked")
        return request.app.state.agent_operations.run(
            session_id, step,
            lambda: run.step(_sessions(request), step.operation_id, step.expected_turn, provider),
        )
    return request.app.state.agent_operations.run(
        session_id, step,
        lambda: execute_agent_turn(
            _sessions(request), session_id, step.objective, provider, expected_turn=step.expected_turn
        ),
    )


def _baseline_run(request: Request, session_id: str) -> BaselineRun:
    run = request.app.state.baselines.get(session_id)
    if run is None:
        raise HTTPException(404, "Baseline run not found.")
    return run


@router.post("/baseline/runs", status_code=201)
def start_baseline(request: Request) -> dict:
    try:
        run = request.app.state.baselines.start()
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"session_id": run.header["session_id"], "observation": run.header["initial"], "run": run.progress()}


@router.get("/baseline/runs")
def list_baselines(request: Request) -> list[str]:
    return list(request.app.state.baselines.sessions())


@router.get("/baseline/runs/{session_id}")
def baseline_progress(request: Request, session_id: str) -> dict:
    return _baseline_run(request, session_id).progress()


@router.post("/baseline/runs/{session_id}/finish")
def finish_baseline(request: Request, session_id: str, reason: Literal["aborted", "technical_error"]) -> dict:
    return _baseline_run(request, session_id).finish(reason)


@router.get("/baseline/runs/{session_id}/trace")
def export_baseline(request: Request, session_id: str) -> Response:
    run = _baseline_run(request, session_id)
    return Response(
        run.export(), media_type="application/x-ndjson",
        headers={"Content-Disposition": f'attachment; filename="{run.header["run_id"]}.jsonl"'},
    )
