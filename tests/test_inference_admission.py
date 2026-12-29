"""No API key, network transport or live provider is used by these tests."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from backend.agent.reservations import LEASE, ReservationStore
from backend.api.public_limits import PublicFailure
from backend.api.public_schemas import PublicActionRequest, PublicAgentStepRequest
from backend.public_main import create_public_app


@pytest.fixture
def setup(tmp_path):
    clock = [datetime(2026, 1, 1, tzinfo=timezone.utc)]
    path = tmp_path / "admission.sqlite"
    app = create_public_app(clock=lambda: clock[0], reservation_store=ReservationStore.initialize(path))
    return app.state, clock, path


def run(state, game, operation, name="op-1", turn=0, version=1, objective="Explore"):
    request = PublicAgentStepRequest(operation_id=name, expected_turn=turn, objective=objective)
    return state.admission.run(game.session_id, game.access_token, version, request, operation)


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
                session.credential_generation += 1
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
                    session.credential_generation += 1
        return {"type": "move", "direction": "west"}

    with pytest.raises(PublicFailure):
        run(state, game, change_state)
    assert statuses(path) == ["discarded"]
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
