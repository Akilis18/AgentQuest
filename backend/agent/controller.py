"""Apply one supervised Agent proposal to its observed game run."""

from contextlib import nullcontext
from uuid import uuid4

from pydantic import ValidationError

from backend.engine.models import ActionRequest, GameStatus
from backend.engine.observations import Observation
from backend.engine.session import GameSessions

from .memory import RunMemory, memory_enabled, memory_lock, run_memories
from .models import AgentContext, AgentDecision, AgentTurnError, AgentTurnOutcome, AgentTurnResult
from .provider import DecisionError, DecisionProvider, ErrorKind


def execute_agent_turn(
    sessions: GameSessions, session_id: str, objective: str, provider: DecisionProvider,
    *, expected_turn: int | None = None, use_memory: bool | None = None,
) -> AgentTurnResult:
    session = sessions.get(session_id)
    if session is None:
        return AgentTurnResult(
            session_id=session_id, outcome=AgentTurnOutcome.UNKNOWN_SESSION,
            error=AgentTurnError(code="unknown_session", message="Game session not found."),
        )

    enabled = memory_enabled() if use_memory is None else use_memory
    guard = memory_lock if enabled else nullcontext()
    memory = None
    summary = None
    with guard:
        snapshot = session.snapshot()
        observed = snapshot.observation
        if enabled and observed.status == GameStatus.IN_PROGRESS and expected_turn in (None, observed.turn):
            memory = run_memories.get(snapshot.run)
            if memory is None:
                memory = run_memories[snapshot.run] = RunMemory(observed)
            summary = memory.summary(observed)

    def failure(
        outcome: AgentTurnOutcome,
        message: str,
        *,
        code: str | None = None,
        observation: Observation | None = None,
        decision: AgentDecision | None = None,
    ) -> AgentTurnResult:
        current = observation if observation is not None else session.observation()
        return AgentTurnResult(
            session_id=session_id, outcome=outcome, observed_turn=observed.turn,
            resulting_turn=current.turn, observation=current, decision=decision,
            error=AgentTurnError(code=code or outcome.value, message=message),
        )

    if observed.status != GameStatus.IN_PROGRESS:
        return failure(AgentTurnOutcome.TERMINAL, "Restart before requesting an Agent turn.", observation=observed)
    if expected_turn is not None and expected_turn != observed.turn:
        return failure(AgentTurnOutcome.STALE, "The displayed turn is out of date.", observation=observed)
    try:
        context = AgentContext(
            objective=objective, observation=observed,
            last_action_result=snapshot.last_action_result, memory=summary,
        )
    except ValidationError:
        return failure(AgentTurnOutcome.INVALID_OBJECTIVE, "Enter a nonempty player objective.")

    try:
        proposed = provider.generate_decision(context)
    except DecisionError as exc:
        if exc.kind in {ErrorKind.MALFORMED_JSON, ErrorKind.SCHEMA_VALIDATION}:
            return failure(AgentTurnOutcome.INVALID_DECISION, "The provider returned an invalid decision.", code=exc.kind)
        return failure(AgentTurnOutcome.PROVIDER_FAILURE, "The provider could not generate a decision.", code=exc.kind)
    except Exception:
        return failure(AgentTurnOutcome.PROVIDER_FAILURE, "The provider failed unexpectedly.", code=ErrorKind.SERVICE)

    try:
        # Validate the serialized fields rather than trusting an existing model
        # instance, whose nested action can have been mutated.
        if isinstance(proposed, AgentDecision):
            proposed = proposed.model_dump(warnings=False)
        decision = AgentDecision.model_validate(proposed)
    except ValidationError:
        return failure(AgentTurnOutcome.INVALID_DECISION, "The provider returned an invalid decision.")

    request = ActionRequest(request_id=str(uuid4()), expected_turn=observed.turn, action=decision.action)
    with guard:
        execution, current = session.submit_if_current(request, run=snapshot.run)
        if memory is not None and execution is not None:
            memory.record(observed, current, request.action, execution)
    if execution is None:
        return failure(
            AgentTurnOutcome.STALE, "The game changed during inference.",
            observation=current, decision=decision,
        )
    return AgentTurnResult(
        session_id=session_id, outcome=AgentTurnOutcome(execution.status.value),
        observed_turn=observed.turn, resulting_turn=current.turn, decision=decision,
        execution=execution, observation=current,
    )
