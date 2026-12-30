"""In-memory public ownership. No bearer token is retained after issuance."""

import hashlib
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from threading import Lock
from uuid import uuid4

from backend.engine.models import ActionResult, WorldDefinition
from backend.engine.session import GameSession

from .public_limits import CreationLimits, PublicFailure, Window, charge
from .public_schemas import (
    TOKEN_PREFIX, AgentSettings, CreatedGame, PublicActionRequest, PublicAgentSettings, PublicAgentStepRequest,
    PublicGame, TokenGrant,
)


IDLE = timedelta(minutes=30)
LIFETIME = timedelta(hours=2)
TOKEN_LIFETIME = timedelta(minutes=20)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def verifier(token: str) -> bytes:
    return hashlib.sha256(token.encode("ascii")).digest()


@dataclass
class AgentReceipt:
    version: int
    request: PublicAgentStepRequest
    result: ActionResult | None = None
    failure: tuple[int, str] | None = None
    state: str = "reserving"


@dataclass(frozen=True)
class SyntheticCredential:
    """Readiness metadata only. No key material or provider configuration."""

    session_id: str
    generation: int
    expires_at: datetime


@dataclass
class PublicSession:
    session_id: str
    game: GameSession
    deadline: datetime
    last_used: datetime
    token_deadline: datetime
    token_verifier: bytes = field(default=b"", repr=False)
    run_version: int = 1
    actions: dict[str, tuple[int, PublicActionRequest, ActionResult]] = field(default_factory=dict)
    restarts: dict[str, tuple[int, PublicGame]] = field(default_factory=dict)
    lock: Lock = field(default_factory=Lock, repr=False)
    token_requests: Window = field(default_factory=lambda: Window(60))
    requests: Window = field(default_factory=lambda: Window(30))
    manual_actions: Window = field(default_factory=lambda: Window(20))
    restart_requests: Window = field(default_factory=lambda: Window(3))
    agent_attempts: Window = field(default_factory=lambda: Window(4))
    agent_receipts: dict[str, AgentReceipt] = field(default_factory=dict, repr=False)
    active_agent: str | None = None
    settings_version: int = 1
    credential_generation: int = 0
    settings: AgentSettings = field(default_factory=AgentSettings)
    credential: SyntheticCredential | None = None

    def connect_synthetic(self, expires_at: datetime) -> SyntheticCredential:
        """Caller holds the authorized session lock."""
        self.credential_generation += 1
        self.credential = SyntheticCredential(self.session_id, self.credential_generation, expires_at)
        return self.credential

    def disconnect(self) -> None:
        self.credential_generation += 1
        self.credential = None

    def issue(self, now: datetime) -> TokenGrant:
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        self.token_verifier = verifier(token)
        self.token_requests = Window(60)
        self.token_deadline = min(now + TOKEN_LIFETIME, self.deadline)
        return TokenGrant(access_token=token, expires_at=self.token_deadline)

    def expired(self, now: datetime) -> bool:
        return now >= self.deadline or now >= self.last_used + IDLE

    def view(self) -> PublicGame:
        return PublicGame(session_id=self.session_id, run_version=self.run_version,
                          observation=self.game.observation())

    def check_capacity(self) -> None:
        if len(self.actions) + len(self.restarts) + len(self.agent_receipts) >= 1000:
            raise PublicFailure(409, "operation_limit")

    def submit(self, version: int, request: PublicActionRequest) -> ActionResult:
        previous = self.actions.get(request.request_id)
        if previous is not None:
            if previous[:2] != (version, request):
                raise PublicFailure(409, "request_conflict")
            return previous[2]
        if version != self.run_version:
            raise PublicFailure(409, "stale_run")
        self.check_capacity()
        charge(self.last_used, self.manual_actions)
        result = self.game.submit(request)
        self.actions[request.request_id] = (version, request, result)
        return result

    def restart(self, version: int, operation_id: str) -> PublicGame:
        previous = self.restarts.get(operation_id)
        if previous is not None:
            if previous[0] != version:
                raise PublicFailure(409, "request_conflict")
            return previous[1]
        if version != self.run_version:
            raise PublicFailure(409, "stale_run")
        self.check_capacity()
        charge(self.last_used, self.restart_requests)
        self.game.restart()
        self.run_version += 1
        result = self.view()
        self.restarts[operation_id] = (version, result)
        return result


class PublicSessions:
    """The registry protects membership. Each session serializes its own operations."""

    def __init__(self, world: WorldDefinition, clock: Callable[[], datetime] = utc_now,
                 *, max_sessions: int = 200):
        if type(max_sessions) is not int or not 1 <= max_sessions <= 200:
            raise ValueError("max_sessions must be between 1 and 200.")
        self._world = world
        self._clock = clock
        self._capacity = max_sessions
        self._creation = CreationLimits()
        self._closed = False
        self._lock = Lock()
        self._sessions: dict[str, PublicSession] = {}

    def now(self) -> datetime:
        return self._clock()

    def _remove(self, session: PublicSession) -> None:
        # Caller owns the session lock. Never wait for a session with the registry locked.
        with self._lock:
            self._sessions.pop(session.session_id, None)
        session.token_verifier = b""
        session.disconnect()
        session.actions.clear()
        session.restarts.clear()
        session.agent_receipts.clear()
        session.active_agent = None

    def cleanup(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._creation.prune(self._clock())
        for session in sessions:
            with session.lock:
                now = self._clock()
                if session.expired(now) or now >= session.token_deadline:
                    self._remove(session)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            sessions = list(self._sessions.values())
            self._creation.buckets.clear()
        for session in sessions:
            with session.lock:
                self._remove(session)

    def admit_creation(self, peer: str) -> None:
        with self._lock:
            if self._closed:
                raise PublicFailure(503, "service_unavailable")
            self._creation.admit(peer, self._clock())

    def create(self, peer: str = "127.0.0.1") -> CreatedGame:
        self.admit_creation(peer)
        return self.create_admitted()

    def create_admitted(self) -> CreatedGame:
        self.cleanup()
        game = GameSession(self._world)
        with self._lock:
            if self._closed:
                raise PublicFailure(503, "service_unavailable")
            if len(self._sessions) >= self._capacity:
                raise PublicFailure(429, "session_capacity", 30)
            now = self._clock()
            sid = str(uuid4())
            while sid in self._sessions:
                sid = str(uuid4())
            session = PublicSession(sid, game, now + LIFETIME, now, now)
            grant = session.issue(now)
            initial = session.view()
            self._sessions[sid] = session
        return CreatedGame(**initial.model_dump(), **grant.model_dump(),
                           settings=PublicAgentSettings())

    @contextmanager
    def authorize(self, sid: str, token: str, *, count_request: bool = True) -> Iterator[PublicSession]:
        with self._lock:
            session = self._sessions.get(sid)
        if session is None:
            raise PublicFailure(401, "access_invalid")
        with session.lock:
            if self._closed or not secrets.compare_digest(session.token_verifier, verifier(token)):
                raise PublicFailure(401, "access_invalid")
            now = self._clock()
            if session.expired(now) or now >= session.token_deadline:
                self._remove(session)
                raise PublicFailure(401, "access_expired")
            if count_request:
                charge(now, session.token_requests, session.requests)
                session.last_used = now
            yield session

    def renew(self, sid: str, token: str, *, count_request: bool = True) -> TokenGrant:
        with self.authorize(sid, token, count_request=count_request) as session:
            if session.active_agent is not None:
                raise PublicFailure(409, "agent_busy")
            return session.issue(session.last_used)

    def terminate(self, sid: str, token: str) -> None:
        with self.authorize(sid, token, count_request=False) as session:
            self._remove(session)
