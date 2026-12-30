"""No API key, network transport or live provider is used by these tests."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from unittest.mock import Mock

import pytest
from httpx import Response

from backend.agent.admission import InferenceAdmission
from backend.agent.memory import run_memories
from backend.agent.models import AgentDecision
from backend.agent.reservations import LEASE, ReservationStore
from backend.api.public_limits import PublicFailure
from backend.api.public_schemas import AgentSettings, PublicActionRequest, PublicAgentStepRequest
from backend.public_main import create_public_app


@pytest.fixture
def setup(tmp_path):
    clock = [datetime(2026, 1, 1, tzinfo=timezone.utc)]
    path = tmp_path / "admission.sqlite"
    app = create_public_app(clock=lambda: clock[0], reservation_store=ReservationStore.initialize(path))
    return app.state, clock, path


def run(state, game, operation, name="op-1", turn=0, version=1, objective="Explore"):
    request = PublicAgentStepRequest(operation_id=name, expected_turn=turn, objective=objective)
    with state.sessions.authorize(game.session_id, game.access_token, count_request=False) as session:
        credential = session.credential or session.connect_synthetic(session.deadline)
        settings_version = session.settings_version

    def respond(context):
        return {"action": operation(), "explanation": "Test.", "model": "fixture", "provider": "mock"}

    return state.admission.run(game.session_id, game.access_token, version, request, respond,
                               credential=credential, settings_version=settings_version)


def mock_action():
    return Mock(return_value={"type": "move", "direction": "north"})


def statuses(path):
    with closing(sqlite3.connect(path)) as db:
        return [row[0] for row in db.execute("SELECT status FROM reservations ORDER BY rowid")]


def test_idempotency_and_rejections_do_not_dispatch(setup):
    state, _, path = setup
    game = state.sessions.create()
    action = mock_action()
    result = run(state, game, action)
    assert result.turn == 1 and result.status == "blocked"
    assert run(state, game, action) == result
    for args, error in [
        ({"objective": "Changed"}, "agent_operation_conflict"),
        ({"name": "other"}, "stale_turn"),
        ({"name": "other", "version": 2, "turn": 1}, "stale_run"),
    ]:
        with pytest.raises(PublicFailure, match=error):
            run(state, game, action, **args)
    action.assert_called_once_with()
    assert statuses(path) == ["completed"]
    other = state.sessions.create()
    with pytest.raises(PublicFailure, match="access_invalid"):
        run(state, game.model_copy(update={"access_token": other.access_token}), action)
    action.assert_called_once_with()


def test_parallel_admissions_and_active_session_limit(setup):
    state, _, path = setup
    games = [state.sessions.create() for _ in range(5)]
    gate = Barrier(5)
    release = Event()

    def pause():
        gate.wait(timeout=5)
        assert release.wait(timeout=5)
        return {"type": "move", "direction": "east"}

    blocked = Mock()
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(run, state, game, pause) for game in games[:4]]
        try:
            gate.wait(timeout=5)
            assert statuses(path) == ["pending"] * 4
            for name, reason in [("op-1", "agent_operation_pending"), ("op-2", "agent_busy")]:
                with pytest.raises(PublicFailure, match=reason):
                    run(state, games[0], blocked, name)
            with pytest.raises(PublicFailure, match="inference_capacity"):
                run(state, games[4], blocked)
            blocked.assert_not_called()
        finally:
            release.set()
        assert [f.result(timeout=5).turn for f in futures] == [1] * 4
    assert statuses(path) == ["completed"] * 4
    assert run(state, games[4], mock_action()).turn == 1


def test_minute_and_session_budget_survive_restarts(setup):
    state, clock, path = setup
    game = state.sessions.create()
    action = mock_action()
    for index in range(30):
        if index and not index % 4:
            if index == 4:
                with pytest.raises(PublicFailure, match="agent_rate_limited") as error:
                    run(state, game, action, "extra", 4)
                assert error.value.retry_after == 60
                assert action.call_count == 4
            clock[0] += timedelta(minutes=1)
        if index == 16:
            with state.sessions.authorize(game.session_id, game.access_token) as session:
                session.restart(1, "new-run")
                session.connect_synthetic(session.deadline)
        version = 1 if index < 16 else 2
        turn = index if version == 1 else index - 16
        run(state, game, action, f"step-{index}", turn, version)
    with pytest.raises(PublicFailure, match="session_budget_exhausted"):
        run(state, game, action, "extra", 14, 2)
    assert action.call_count == len(statuses(path)) == 30


@pytest.mark.parametrize(("error", "code", "status"), [
    (TimeoutError("synthetic-private"), "provider_timeout", "uncertain"),
    (RuntimeError("synthetic-private"), "provider_failure", "failed"),
    (KeyboardInterrupt(), "agent_operation_indeterminate", "uncertain"),
])
def test_failure_is_spent_and_never_retried(setup, error, code, status, caplog):
    state, _, path = setup
    game = state.sessions.create()
    operation = Mock(side_effect=error)
    if isinstance(error, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            run(state, game, operation)
    else:
        with pytest.raises(PublicFailure, match=code):
            run(state, game, operation)
    with pytest.raises(PublicFailure, match=code):
        run(state, game, operation)
    operation.assert_called_once_with()
    assert statuses(path) == [status]
    assert "synthetic-private" not in caplog.text
    with state.sessions.authorize(game.session_id, game.access_token) as session:
        assert session.game.observation().turn == 0


def test_invalid_model_output_has_no_game_effect(setup):
    state, _, path = setup
    game = state.sessions.create()
    operation = Mock(return_value={"type": "move", "direction": "diagonal"})
    with pytest.raises(PublicFailure, match="invalid_decision"):
        run(state, game, operation)
    assert statuses(path) == ["failed"]
    with state.sessions.authorize(game.session_id, game.access_token) as session:
        assert session.game.observation().turn == 0


def test_redirect_response_is_not_followed(setup):
    state, _, path = setup
    game = state.sessions.create()
    transport = Mock(return_value=Response(307, headers={"Location": "https://example.invalid/redirect"}))
    request = PublicAgentStepRequest(operation_id="redirect", expected_turn=0, objective="Explore")
    with state.sessions.authorize(game.session_id, game.access_token) as session:
        credential = session.connect_synthetic(session.deadline)
    with pytest.raises(PublicFailure, match="invalid_decision"):
        state.admission.run(game.session_id, game.access_token, 1, request, transport,
                            credential=credential, settings_version=1)
    transport.assert_called_once()
    assert statuses(path) == ["failed"] and not session.game.history()


@pytest.mark.parametrize("change", ["restart", "manual", "settings", "credential", "shutdown", "terminate", "expire"])
def test_guarded_completion_after_state_change(setup, change):
    state, clock, path = setup
    game = state.sessions.create()

    def change_state():
        if change == "shutdown":
            state.admission.set_enabled(False)
            state.admission.set_enabled(True)
        elif change == "terminate":
            state.sessions.terminate(game.session_id, game.access_token)
        elif change == "expire":
            clock[0] += timedelta(minutes=20)
        else:
            with state.sessions.authorize(game.session_id, game.access_token) as session:
                if change == "restart":
                    session.restart(1, "reset")
                elif change == "manual":
                    session.submit(1, PublicActionRequest.model_validate({
                        "request_id": "manual", "expected_turn": 0,
                        "action": {"type": "move", "direction": "east"},
                    }))
                elif change == "settings":
                    session.settings_version += 1
                else:
                    session.disconnect()
        return {"type": "move", "direction": "west"}

    with pytest.raises(PublicFailure):
        run(state, game, change_state)
    assert statuses(path) == ["uncertain" if change == "expire" else "discarded"]
    if change not in ("terminate", "expire"):
        with state.sessions.authorize(game.session_id, game.access_token) as session:
            assert session.game.observation().turn == int(change == "manual")


def test_shutdown_and_missing_store_fail_closed_but_manual_works(setup):
    state, _, path = setup
    game = state.sessions.create()
    blocked = Mock()
    state.admission.set_enabled(False)
    with pytest.raises(PublicFailure, match="agent_unavailable"):
        run(state, game, blocked)
    state.admission.set_enabled(True)
    path.unlink()
    with pytest.raises(PublicFailure, match="admission_unavailable"):
        run(state, game, blocked)
    blocked.assert_not_called()
    assert not path.exists()
    with state.sessions.authorize(game.session_id, game.access_token) as session:
        assert session.restart(1, "reset").run_version == 2


def test_pending_reservations_survive_process_replacement_and_expire(setup):
    state, clock, path = setup
    store = ReservationStore(path)
    for _ in range(4):
        store.reserve(clock[0])
    restarted = create_public_app(clock=lambda: clock[0], reservation_store=ReservationStore(path)).state
    game = restarted.sessions.create()
    action = mock_action()
    with pytest.raises(PublicFailure, match="inference_capacity"):
        run(restarted, game, action)
    action.assert_not_called()
    clock[0] += LEASE
    assert run(restarted, game, action).turn == 1
    assert statuses(path) == ["uncertain"] * 4 + ["completed"]
    with closing(sqlite3.connect(path)) as db:
        assert [row[1] for row in db.execute("PRAGMA table_info(reservations)")] == [
            "id", "started", "lease_until", "status",
        ]
    assert game.access_token.encode() not in path.read_bytes()
    assert game.session_id.encode() not in path.read_bytes()
    assert b"Explore" not in path.read_bytes()


def test_daily_budget_is_atomic_and_resets_at_utc_midnight(setup):
    state, clock, path = setup
    clock[0] += timedelta(hours=23, minutes=59)
    store = ReservationStore(path)
    for _ in range(299):
        store.finish(store.reserve(clock[0]), "failed")
    game = state.sessions.create()
    action = mock_action()
    run(state, game, action)
    with pytest.raises(PublicFailure, match="daily_budget") as error:
        run(state, game, action, "next", 1)
    assert error.value.retry_after == 60
    action.assert_called_once_with()
    assert len(statuses(path)) == 300
    clock[0] += timedelta(minutes=1)
    assert run(state, game, action, "next", 1).turn == 2


def test_concurrent_store_reservations_share_capacity(setup):
    _, clock, path = setup
    gate = Barrier(8)

    def reserve():
        gate.wait(timeout=5)
        try:
            return ReservationStore(path).reserve(clock[0])
        except PublicFailure as exc:
            assert exc.code == "inference_capacity"
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        reservations = list(pool.map(lambda _: reserve(), range(8)))
    assert len({r for r in reservations if r}) == 4
    assert statuses(path) == ["pending"] * 4


def test_credential_and_settings_readiness_precedes_reservation(setup, monkeypatch):
    state, clock, path = setup
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-owner-canary")
    owner_factory = Mock(side_effect=AssertionError)
    monkeypatch.setattr("backend.agent.factory.create_provider", owner_factory)
    game, other = state.sessions.create(), state.sessions.create()
    callback = Mock()
    request = PublicAgentStepRequest(operation_id="step", expected_turn=0, objective="Explore")

    def reject(binding, version=1, code="credential_unavailable"):
        with pytest.raises(PublicFailure, match=code) as error:
            state.admission.run(game.session_id, game.access_token, 1, request, callback,
                                credential=binding, settings_version=version)
        assert game.session_id not in str(error.value)

    reject(None)
    with state.sessions.authorize(other.session_id, other.access_token) as session:
        foreign = session.connect_synthetic(session.deadline)
    with state.sessions.authorize(game.session_id, game.access_token) as session:
        original = session.connect_synthetic(clock[0] + timedelta(minutes=1))
    reject(foreign)
    reject(original, 2, "stale_settings")
    clock[0] += timedelta(minutes=1)
    reject(original)
    with state.sessions.authorize(game.session_id, game.access_token) as session:
        fresh = session.connect_synthetic(session.deadline)
        session.settings = AgentSettings().model_copy(update={"model": "unsupported"})
    reject(original)
    reject(fresh, code="invalid_settings")
    with state.sessions.authorize(game.session_id, game.access_token) as session:
        session.disconnect()
        assert session.game.history() == ()
    reject(fresh)
    callback.assert_not_called()
    owner_factory.assert_not_called()
    assert statuses(path) == []


def test_single_commit_and_memory_isolation(setup, monkeypatch):
    state, _, path = setup
    first, second = state.sessions.create(), state.sessions.create()
    seen = []

    def decide(context):
        seen.append(context)
        return AgentDecision(action={"type": "move", "direction": "north"},
                             explanation="Check the wall.", provider="mock", model="fixture")

    for game in (first, second):
        with state.sessions.authorize(game.session_id, game.access_token) as session:
            session.settings = AgentSettings(memory_enabled=True, planning_enabled=True)
            credential = session.connect_synthetic(session.deadline)
            commit = Mock(wraps=session.game.submit_if_current)
            monkeypatch.setattr(session.game, "submit_if_current", commit)
        request = PublicAgentStepRequest(operation_id="step", expected_turn=0, objective="Explore")
        args = (game.session_id, game.access_token, 1, request, decide)
        result = state.admission.run(*args, credential=credential, settings_version=1)
        assert state.admission.run(*args, credential=credential, settings_version=1) == result
        commit.assert_called_once()
        with state.sessions.authorize(game.session_id, game.access_token) as session:
            memory = run_memories[session.game.snapshot().run]
            assert len(memory.recent) == len(session.game.history()) == 1
            assert memory.plan.active is not None
    assert len(seen) == 2 and all(not context.memory.recent_actions for context in seen)
    assert all(context.plan.active is not None for context in seen)
    assert statuses(path) == ["completed", "completed"]


@pytest.mark.parametrize("boundary", ["reserved", "dispatch_authorized", "in_flight", "response_received"])
@pytest.mark.parametrize("revoke", ["disconnect", "terminate", "shutdown", "restart", "settings", "replace"])
def test_revocation_barriers(setup, monkeypatch, boundary, revoke):
    from backend.agent import admission

    state, _, path = setup
    game = state.sessions.create()
    with state.sessions.authorize(game.session_id, game.access_token) as session:
        session.settings = AgentSettings(memory_enabled=True, planning_enabled=True)
        original_run = session.game.snapshot().run
    paused, release = Event(), Event()
    calls = Mock()

    def pause():
        paused.set()
        assert release.wait(5)

    def decide():
        calls()
        if boundary == "in_flight":
            pause()
        return {"type": "move", "direction": "east"}

    if boundary == "reserved":
        original = state.admission._store.verify_pending
        def verify(*args):
            original(*args)
            pause()
        monkeypatch.setattr(state.admission._store, "verify_pending", verify)
    elif boundary == "dispatch_authorized":
        original = admission.Thread

        def delayed_worker(*, target, **kwargs):
            def delayed():
                pause()
                target()
            return original(target=delayed, **kwargs)
        monkeypatch.setattr(admission, "Thread", delayed_worker)
    elif boundary == "response_received":
        original = admission.validate_decision
        def validate(value):
            decision = original(value)
            pause()
            return decision
        monkeypatch.setattr(admission, "validate_decision", validate)

    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(run, state, game, decide)
        try:
            assert paused.wait(5)
            assert session.agent_receipts["op-1"].state == boundary
            if revoke == "shutdown":
                state.admission.set_enabled(False)
            elif revoke == "terminate":
                state.sessions.terminate(game.session_id, game.access_token)
            else:
                with state.sessions.authorize(game.session_id, game.access_token) as locked:
                    if revoke == "disconnect":
                        locked.disconnect()
                    elif revoke == "settings":
                        locked.settings_version += 1
                    elif revoke == "replace":
                        locked.connect_synthetic(locked.deadline)
                    else:
                        locked.restart(1, "restart")
        finally:
            release.set()
        with pytest.raises(PublicFailure):
            task.result(timeout=5)
    assert calls.call_count == int(boundary in ("in_flight", "response_received"))
    assert session.game.history() == () and original_run not in run_memories
    assert statuses(path) == ["discarded"]


def test_restart_contends_with_authorized_commit(setup, monkeypatch):
    from backend.agent import admission

    state, _, path = setup
    game = state.sessions.create()
    entered, release, waiting = Event(), Event(), Event()
    original = admission.commit_turn

    def guarded(*args):
        entered.set()
        assert release.wait(5)
        return original(*args)

    def restart():
        waiting.set()
        with state.sessions.authorize(game.session_id, game.access_token) as session:
            return session.restart(1, "restart")

    monkeypatch.setattr(admission, "commit_turn", guarded)
    callback = mock_action()
    with ThreadPoolExecutor(max_workers=2) as pool:
        step = pool.submit(run, state, game, callback)
        try:
            assert entered.wait(5)
            reset = pool.submit(restart)
            assert waiting.wait(5)
            assert not reset.done()
        finally:
            release.set()
        assert step.result(timeout=5).turn == 1
        assert reset.result(timeout=5).observation.turn == 0
    assert run(state, game, callback).turn == 1
    callback.assert_called_once_with()
    assert statuses(path) == ["completed"]
    with state.sessions.authorize(game.session_id, game.access_token) as session:
        assert session.run_version == 2 and not session.game.history()


def test_hung_transport_keeps_slots_and_late_response_cannot_commit(setup):
    state, _, path = setup
    state.admission = InferenceAdmission(state.sessions, state.admission._store, timeout=0.2)
    games = [state.sessions.create() for _ in range(5)]
    release, settled = Event(), Event()
    entered = Barrier(5)
    original = state.admission._release

    def released(session):
        original(session)
        if state.admission._active == 0:
            settled.set()

    state.admission._release = released

    def hang():
        entered.wait(timeout=5)
        assert release.wait(5)
        return {"type": "move", "direction": "east"}

    with ThreadPoolExecutor(max_workers=4) as pool:
        tasks = [pool.submit(run, state, game, hang) for game in games[:4]]
        try:
            entered.wait(timeout=5)
            for task in tasks:
                with pytest.raises(PublicFailure, match="provider_timeout"):
                    task.result(timeout=2)
            assert statuses(path) == ["uncertain"] * 4
            blocked = Mock()
            for game, name, code in [(games[0], "op-1", "provider_timeout"),
                                     (games[0], "new", "agent_busy"),
                                     (games[4], "new", "inference_capacity")]:
                with pytest.raises(PublicFailure, match=code):
                    run(state, game, blocked, name)
            blocked.assert_not_called()
        finally:
            release.set()
        assert settled.wait(5)
    assert all(not session.game.history() for session in state.sessions._sessions.values())
    assert run(state, games[4], mock_action()).turn == 1


def test_store_replacement_and_failed_finalization(setup, caplog):
    state, _, path = setup
    game = state.sessions.create()
    operation = mock_action()
    def remove_store():
        path.rename(path.with_suffix(".old"))
        return operation()

    result = run(state, game, remove_store)
    assert result.turn == 1
    assert "reservation_finalize_failed" in caplog.text
    assert run(state, game, operation) == result
    ReservationStore.initialize(path)
    with pytest.raises(PublicFailure, match="agent_unavailable"):
        run(state, game, operation, "next", 1)
    state.admission.set_enabled(True)
    with pytest.raises(PublicFailure, match="admission_unavailable"):
        run(state, game, operation, "next", 1)
    operation.assert_called_once_with()
    assert statuses(path) == []


def test_missing_reservation_stops_dispatch(setup, monkeypatch, caplog):
    state, _, path = setup
    game = state.sessions.create()
    callback = Mock()
    store = state.admission._store
    original = store.reserve

    def missing(now):
        reservation = original(now)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DELETE FROM reservations WHERE id=?", (reservation,))
        return reservation

    monkeypatch.setattr(store, "reserve", missing)
    with pytest.raises(PublicFailure, match="admission_unavailable"):
        run(state, game, callback)
    callback.assert_not_called()
    assert "reservation_invalid" in caplog.text and "reservation_finalize_failed" in caplog.text
    assert game.session_id not in caplog.text and game.access_token not in caplog.text
    with state.sessions.authorize(game.session_id, game.access_token) as session:
        assert not session.game.history()
        assert session.active_agent is None


def test_deadline_before_dispatch_and_late_validation(setup, monkeypatch):
    from backend.agent import admission

    state, _, path = setup
    game = state.sessions.create()
    ticks = [0.]
    monkeypatch.setattr(admission, "monotonic", lambda: ticks[0])
    store = state.admission._store
    original = store.verify_pending

    def delayed(*args):
        original(*args)
        ticks[0] += 30

    monkeypatch.setattr(store, "verify_pending", delayed)
    callback = mock_action()
    with pytest.raises(PublicFailure, match="provider_timeout"):
        run(state, game, callback)
    callback.assert_not_called()
    monkeypatch.setattr(store, "verify_pending", original)
    validate = admission.validate_decision

    def late(value):
        decision = validate(value)
        ticks[0] += 30
        return decision

    monkeypatch.setattr(admission, "validate_decision", late)
    with pytest.raises(PublicFailure, match="provider_timeout"):
        run(state, game, callback, "late")
    callback.assert_called_once_with()
    assert statuses(path) == ["uncertain", "uncertain"]
    with state.sessions.authorize(game.session_id, game.access_token) as session:
        assert not session.game.history()
    with pytest.raises(ValueError):
        InferenceAdmission(state.sessions, store, timeout=LEASE.total_seconds())
