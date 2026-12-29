"""Provider-independent admission for offline operations. No HTTP route calls it."""

from collections.abc import Callable
from threading import Lock

from pydantic import ValidationError

from backend.api.access import AgentReceipt, PublicSession, PublicSessions
from backend.api.public_limits import PublicFailure
from backend.api.public_schemas import PublicActionRequest, PublicAgentStepRequest
from backend.engine.models import ActionResult, GameStatus

from .reservations import ReservationStore, Status


class InferenceAdmission:
    """Reserve before dispatch and commit only against the original authorized state."""

    def __init__(self, sessions: PublicSessions, store: ReservationStore):
        self._sessions = sessions
        self._store = store
        self._gate = Lock()
        self._enabled = True
        self._generation = 0
        self._active = 0

    def set_enabled(self, enabled: bool) -> None:
        with self._gate:
            if enabled != self._enabled:
                self._enabled = enabled
                self._generation += 1

    def _claim(self, session: PublicSession, version: int, request: PublicAgentStepRequest) -> int:
        if session.active_agent is not None:
            raise PublicFailure(409, "agent_busy")
        if version != session.run_version:
            raise PublicFailure(409, "stale_run")
        session.check_capacity()
        if len(session.agent_receipts) >= 30:
            raise PublicFailure(409, "session_budget_exhausted")
        delay = session.agent_attempts.delay(session.last_used)
        if delay:
            raise PublicFailure(429, "agent_rate_limited", delay)
        with self._gate:
            if not self._enabled:
                raise PublicFailure(503, "agent_unavailable")
            if self._active >= 4:
                raise PublicFailure(429, "inference_capacity", 1)
            self._active += 1
            session.active_agent = request.operation_id
            return self._generation

    def run(self, sid: str, token: str, version: int, request: PublicAgentStepRequest,
            operation: Callable[[], object]) -> ActionResult:
        """The mock operation supplies a single canonical action, never a game outcome."""
        request = PublicAgentStepRequest.model_validate(request.model_dump())
        with self._sessions.authorize(sid, token) as session:
            previous = session.agent_receipts.get(request.operation_id)
            if previous is not None:
                if (previous.version, previous.request) != (version, request):
                    raise PublicFailure(409, "agent_operation_conflict")
                if previous.failure:
                    raise PublicFailure(*previous.failure)
                if previous.result is None:
                    raise PublicFailure(409, "agent_operation_pending")
                return previous.result
            snapshot = session.game.snapshot()
            if snapshot.observation.status != GameStatus.IN_PROGRESS:
                raise PublicFailure(409, "terminal_game")
            if snapshot.observation.turn != request.expected_turn:
                raise PublicFailure(409, "stale_turn")
            generation = self._claim(session, version, request)
            settings = (session.settings_version, session.credential_generation)
            admitted_at = session.last_used
            receipt = AgentReceipt(version, request)
            session.agent_receipts[request.operation_id] = receipt

        reservation = None
        status: Status = "uncertain"
        try:
            reservation = self._store.reserve(admitted_at)
            with session.lock:
                session.agent_attempts.events.append(admitted_at)

            # Neither SQLite nor the operation runs under a session or registry lock.
            def check_current() -> None:
                if not self._enabled or self._generation != generation:
                    raise PublicFailure(503, "agent_unavailable")
                if (session.run_version != version or
                        (session.settings_version, session.credential_generation) != settings or
                        session.game.observation().turn != request.expected_turn):
                    raise PublicFailure(409, "stale_operation")

            with self._sessions.authorize(sid, token, count_request=False), self._gate:
                check_current()
            try:
                proposed = operation()
            except TimeoutError:
                raise PublicFailure(504, "provider_timeout") from None
            except Exception:
                status = "failed"
                raise PublicFailure(502, "provider_failure") from None
            try:
                action = PublicActionRequest.model_validate({
                    "request_id": reservation, "expected_turn": request.expected_turn, "action": proposed,
                })
            except ValidationError:
                status = "failed"
                raise PublicFailure(502, "invalid_decision") from None
            status = "discarded"
            with self._sessions.authorize(sid, token, count_request=False), self._gate:
                check_current()
                result, _ = session.game.submit_if_current(action, run=snapshot.run)
                if result is None:
                    raise PublicFailure(409, "stale_operation")
                receipt.result = result
                status = "completed"
                return result
        except PublicFailure as exc:
            with session.lock:
                if reservation is None:
                    session.agent_receipts.pop(request.operation_id, None)
                else:
                    receipt.failure = (exc.status, exc.code)
            raise
        finally:
            with session.lock:
                if reservation is not None and receipt.result is None and receipt.failure is None:
                    receipt.failure = (409, "agent_operation_indeterminate")
                session.active_agent = None
            with self._gate:
                self._active -= 1
            if reservation is not None:
                try:
                    self._store.finish(reservation, status)
                except PublicFailure:
                    # Keep the original outcome and charge. The lease can expire safely.
                    pass
