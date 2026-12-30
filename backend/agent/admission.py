"""Provider-independent admission for offline operations. No HTTP route calls it."""

from collections.abc import Callable
from concurrent.futures import Future
from threading import Lock, Thread
from time import monotonic

from pydantic import ValidationError

from backend.api.access import AgentReceipt, PublicSession, PublicSessions, SyntheticCredential
from backend.api.public_limits import PublicFailure
from backend.api.public_schemas import AgentSettings, PublicActionRequest, PublicAgentStepRequest
from backend.engine.models import ActionResult, GameStatus

from .controller import commit_turn, prepare_turn, validate_decision
from .memory import memory_lock
from .models import AgentContext
from .reservations import LEASE, ReservationStore, Status


class InferenceAdmission:
    """Reserve before dispatch and commit only against the original authorized state."""

    def __init__(self, sessions: PublicSessions, store: ReservationStore, *, timeout: float = 30):
        if not 0 < timeout < LEASE.total_seconds():
            raise ValueError("Attempt deadline must be shorter than the lease.")
        self._timeout = timeout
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

    def _release(self, session: PublicSession) -> None:
        with session.lock, self._gate:
            session.active_agent = None
            self._active -= 1

    def run(self, sid: str, token: str, version: int, request: PublicAgentStepRequest,
            operation: Callable[[AgentContext], object], *, credential: SyntheticCredential | None,
            settings_version: int) -> ActionResult:
        """Admit one mock transport request. Only this caller can commit its response."""
        deadline = monotonic() + self._timeout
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
            self._ready(session, credential, settings_version)
            try:
                settings = AgentSettings.model_validate(session.settings.model_dump())
            except ValidationError:
                raise PublicFailure(422, "invalid_settings") from None
            with memory_lock:
                turn = prepare_turn(snapshot, request.objective, use_memory=settings.memory_enabled,
                                    use_planning=settings.planning_enabled)
            generation = self._claim(session, version, request)
            admitted_at = session.last_used
            receipt = AgentReceipt(version, request)
            session.agent_receipts[request.operation_id] = receipt

        reservation = None
        status: Status = "uncertain"
        response: Future[object] = Future()
        worker_started = False

        def check_current() -> None:
            if not self._enabled or self._generation != generation:
                raise PublicFailure(503, "agent_unavailable")
            self._ready(session, credential, settings_version)
            if (session.run_version != version or session.settings != settings or
                    session.game.observation().turn != request.expected_turn):
                raise PublicFailure(409, "stale_operation")
            if monotonic() >= deadline:
                raise PublicFailure(504, "provider_timeout")

        def transport() -> None:
            # A worker that was scheduled but has not yet begun can still be revoked.
            try:
                with self._sessions.authorize(sid, token, count_request=False), self._gate:
                    check_current()
                    receipt.state = "in_flight"
            except BaseException as exc:
                response.set_exception(exc)
                return
            try:
                response.set_result(operation(turn.context))
            except Exception as exc:
                # A mock's exception must never supply an arbitrary public error code.
                response.set_exception(TimeoutError() if isinstance(exc, TimeoutError) else RuntimeError())
            except BaseException as exc:
                response.set_exception(exc)

        try:
            reservation = self._store.reserve(admitted_at)
            with session.lock:
                session.agent_attempts.events.append(admitted_at)
                receipt.state = "reserved"
            try:
                self._store.verify_pending(reservation, self._sessions.now())
            except PublicFailure:
                self.set_enabled(False)
                raise
            status = "discarded"
            with self._sessions.authorize(sid, token, count_request=False), self._gate:
                check_current()
                receipt.state = "dispatch_authorized"
                # Atomic handoff to the one-shot mock transport. No caller code runs
                # under these locks. The worker checks again on entry.
                worker = Thread(target=transport, daemon=True, name="agentquest-mock")
                worker.start()
                worker_started = True
                status = "uncertain"
            try:
                proposed = response.result(timeout=max(0, deadline - monotonic()))
            except PublicFailure:
                status = "discarded"
                raise
            except TimeoutError:
                raise PublicFailure(504, "provider_timeout") from None
            except Exception:
                status = "failed"
                raise PublicFailure(502, "provider_failure") from None
            with session.lock:
                receipt.state = "response_received"
            try:
                decision = validate_decision(proposed)
                action = PublicActionRequest.model_validate({
                    "request_id": reservation, "expected_turn": request.expected_turn, "action": decision.action,
                })
            except ValidationError:
                status = "failed"
                raise PublicFailure(502, "invalid_decision") from None
            status = "discarded"
            with self._sessions.authorize(sid, token, count_request=False), self._gate, memory_lock:
                check_current()
                receipt.state = "submission_authorized"
                result, _, _ = commit_turn(session.game, turn, action)
                if result is None:
                    raise PublicFailure(409, "stale_operation")
                receipt.result = result
                receipt.state = status = "completed"
                return result
        except PublicFailure as exc:
            with session.lock:
                if reservation is None:
                    session.agent_receipts.pop(request.operation_id, None)
                else:
                    receipt.failure = (exc.status, exc.code)
                    if exc.code == "provider_timeout":
                        status = "uncertain"
                    receipt.state = {"discarded": "revoked", "uncertain": "indeterminate"}.get(status, status)
            raise
        finally:
            with session.lock:
                if reservation is not None and receipt.result is None and receipt.failure is None:
                    receipt.failure = (409, "agent_operation_indeterminate")
                    receipt.state = "indeterminate"
            if reservation is not None:
                try:
                    self._store.finish(reservation, status, self._sessions.now())
                except PublicFailure:
                    # Preserve the result and stop new admissions pending ledger review.
                    self.set_enabled(False)
            if worker_started and not response.done():
                response.add_done_callback(lambda _: self._release(session))
            else:
                self._release(session)

    def _ready(self, session: PublicSession, credential: SyntheticCredential | None,
               settings_version: int) -> None:
        if (credential is None or session.credential != credential or
                credential.session_id != session.session_id or
                credential.generation != session.credential_generation):
            raise PublicFailure(409, "credential_unavailable")
        if self._sessions.now() >= credential.expires_at:
            raise PublicFailure(409, "credential_unavailable")
        if settings_version != session.settings_version:
            raise PublicFailure(409, "stale_settings")
