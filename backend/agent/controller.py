"""Apply one supervised Agent proposal to its observed game run."""

from contextlib import nullcontext
from dataclasses import dataclass
from uuid import uuid4

from pydantic import ValidationError

from backend.engine.models import ActionRequest, ActionResult, GameStatus
from backend.engine.observations import Observation
from backend.engine.session import GameSession, GameSessions, SessionSnapshot

from .memory import RunMemory, memory_enabled, memory_lock, run_memories
from .models import AgentContext, AgentDecision, AgentTurnError, AgentTurnOutcome, AgentTurnResult
from .planning import PlanState, PlanSummary, advance, planning_enabled, prepare
from .provider import DecisionError, DecisionProvider, ErrorKind


@dataclass(frozen=True)
class PreparedTurn:
    snapshot: SessionSnapshot
    context: AgentContext
    memory: RunMemory | None
    prepared: PlanState | None


def prepare_turn(snapshot: SessionSnapshot, objective: str, *, use_memory: bool,
                 use_planning: bool) -> PreparedTurn:
    """Prepare public context under the caller's memory guard. Publish memory only at commit."""
    observed = snapshot.observation
    memory = summary = plan = prepared = None
    if use_memory:
        memory = run_memories.get(snapshot.run)
        if memory is None:
            memory = RunMemory(observed)
        summary = memory.summary(observed)
        if use_planning:
            prepared, plan = prepare(memory.plan, objective.strip(), observed, set(memory.visits))
    context = AgentContext(objective=objective, observation=observed,
                           last_action_result=snapshot.last_action_result, memory=summary, plan=plan)
    return PreparedTurn(snapshot, context, memory, prepared)


def validate_decision(proposed: object) -> AgentDecision:
    # Revalidate serialized fields even for a typed proposal with a mutated nested action.
    if isinstance(proposed, AgentDecision):
        proposed = proposed.model_dump(warnings=False)
    return AgentDecision.model_validate(proposed)


def commit_turn(session: GameSession, turn: PreparedTurn, request: ActionRequest
                ) -> tuple[ActionResult | None, Observation, PlanSummary | None]:
    """The single submission boundary. Caller holds the memory guard when enabled."""
    observed = turn.snapshot.observation
    execution, current = session.submit_if_current(request, run=turn.snapshot.run)
    memory, plan = turn.memory, turn.context.plan
    if memory is not None and execution is not None and execution.turn_consumed:
        run_memories[turn.snapshot.run] = memory
        memory.record(observed, current, request.action, execution)
        if turn.prepared is not None and plan is not None and execution.turn == current.turn == observed.turn + 1:
            memory.plan, plan = advance(
                turn.prepared, plan, observed, current, request.action, execution,
                block_streak=memory.block_streak, visited=set(memory.visits),
            )
    return execution, current, plan


def execute_agent_turn(
    sessions: GameSessions, session_id: str, objective: str, provider: DecisionProvider,
    *, expected_turn: int | None = None, use_memory: bool | None = None, use_planning: bool | None = None,
) -> AgentTurnResult:
    session = sessions.get(session_id)
    if session is None:
        return AgentTurnResult(
            session_id=session_id, outcome=AgentTurnOutcome.UNKNOWN_SESSION,
            error=AgentTurnError(code="unknown_session", message="Game session not found."),
        )

    enabled = memory_enabled() if use_memory is None else use_memory
    planning = planning_enabled() if use_planning is None else use_planning
    guard = memory_lock if enabled else nullcontext()
    with guard:
        snapshot = session.snapshot()
        observed = snapshot.observation
        turn = None
        if (observed.status == GameStatus.IN_PROGRESS and expected_turn in (None, observed.turn)
                and (enabled or not planning)):
            try:
                turn = prepare_turn(snapshot, objective, use_memory=enabled, use_planning=planning)
                if turn.memory is not None:
                    run_memories[snapshot.run] = turn.memory
            except ValidationError:
                pass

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
    if planning and not enabled:
        return failure(
            AgentTurnOutcome.PROVIDER_FAILURE,
            "Set AGENT_MEMORY_ENABLED=true to enable Agent planning.", code=ErrorKind.CONFIGURATION,
        )
    if turn is None:
        return failure(AgentTurnOutcome.INVALID_OBJECTIVE, "Enter a nonempty player objective.")

    try:
        proposed = provider.generate_decision(turn.context)
    except DecisionError as exc:
        if exc.kind in {ErrorKind.MALFORMED_JSON, ErrorKind.SCHEMA_VALIDATION}:
            return failure(AgentTurnOutcome.INVALID_DECISION, "The provider returned an invalid decision.", code=exc.kind)
        return failure(AgentTurnOutcome.PROVIDER_FAILURE, "The provider could not generate a decision.", code=exc.kind)
    except Exception:
        return failure(AgentTurnOutcome.PROVIDER_FAILURE, "The provider failed unexpectedly.", code=ErrorKind.SERVICE)

    try:
        decision = validate_decision(proposed)
    except ValidationError:
        return failure(AgentTurnOutcome.INVALID_DECISION, "The provider returned an invalid decision.")

    request = ActionRequest(request_id=str(uuid4()), expected_turn=observed.turn, action=decision.action)
    with guard:
        execution, current, plan = commit_turn(session, turn, request)
    if execution is None:
        return failure(
            AgentTurnOutcome.STALE, "The game changed during inference.",
            observation=current, decision=decision,
        )
    return AgentTurnResult(
        session_id=session_id, outcome=AgentTurnOutcome(execution.status.value),
        observed_turn=observed.turn, resulting_turn=current.turn, decision=decision,
        execution=execution, observation=current, plan=plan,
    )
