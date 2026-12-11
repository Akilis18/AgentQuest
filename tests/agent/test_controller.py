import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from backend.agent.controller import execute_agent_turn
from backend.agent.models import AgentDecision, AgentTurnOutcome, TokenUsage
from backend.agent.observations import prompt_context
from backend.agent.provider import DecisionError, ErrorKind
from backend.agent.providers.fake_provider import FakeProvider
from backend.engine.models import ActionStatus, GameStatus
from backend.engine.session import GameSessions
from backend.engine.world import load_world


@pytest.fixture
def game():
    sessions = GameSessions(load_world())
    session_id, session = sessions.create()
    return sessions, session_id, session


def fake(action):
    return FakeProvider(json.dumps({"action": action, "explanation": "Try the next step."}))


def move(direction):
    return {"type": "move", "direction": direction}


def step(game, provider, objective="Explore safely"):
    sessions, session_id, _ = game
    return execute_agent_turn(sessions, session_id, objective, provider)


def test_one_call_one_action_and_public_context(game):
    _, session_id, session = game
    received = []

    class RecordingProvider(FakeProvider):
        def generate_decision(self, context):
            received.append(context)
            return super().generate_decision(context).model_copy(update={
                "provider": "fixture", "model": "test-model", "latency_ms": 12.5,
                "usage": TokenUsage(prompt_tokens=30, completion_tokens=10, total_tokens=40),
            })

    provider = RecordingProvider('{"action":{"type":"move","direction":"east"},"explanation":"Explore east."}')
    result = step(game, provider)
    assert len(received) == 1
    assert result.outcome == AgentTurnOutcome.APPLIED
    assert (result.observed_turn, result.resulting_turn) == (0, 1)
    assert result.observation.position == (4, 6)
    assert result.observation.inventory == () and result.observation.health == 3
    assert result.execution == session.history()[0].result
    assert len(session.history()) == 1
    assert result.decision.explanation == "Explore east."
    assert result.decision.provider == "fixture" and result.decision.model == "test-model"
    assert result.decision.latency_ms == 12.5 and result.decision.usage.total_tokens == 40
    payload = prompt_context(received[0])
    assert received[0].objective == "Explore safely"
    assert received[0].observation.position == (3, 6)
    assert len(payload["observation"]["visible_tiles"]) == 5
    assert [obj["id"] for obj in payload["observation"]["objects"]] == ["entrance_plaque"]
    assert {obj.id for obj in result.observation.objects} == {"entrance_plaque"}
    encoded = json.dumps(payload)
    assert all(value not in encoded for value in (session_id, "bronze_key", "vault_treasure", "expected_turn"))

    second = step(game, provider)
    assert received[1].last_action_result == result.execution
    assert result.execution.request_id != second.execution.request_id
    assert second.resulting_turn == 2


def test_blocked_action_consumes_one_turn(game):
    result = step(game, fake(move("north")))
    assert result.outcome == AgentTurnOutcome.BLOCKED
    assert result.execution.status == ActionStatus.BLOCKED
    assert result.resulting_turn == 1 and result.observation.position == (3, 6)
    assert len(game[2].history()) == 1


@pytest.mark.parametrize(("provider", "outcome", "code"), [
    (FakeProvider("invalid JSON"), AgentTurnOutcome.INVALID_DECISION, ErrorKind.MALFORMED_JSON),
    (fake([move("east"), move("east")]), AgentTurnOutcome.INVALID_DECISION, ErrorKind.SCHEMA_VALIDATION),
    (FakeProvider(), AgentTurnOutcome.PROVIDER_FAILURE, ErrorKind.EMPTY_RESPONSE),
    *[
        (FakeProvider(error=DecisionError(kind, "private diagnostic")), AgentTurnOutcome.PROVIDER_FAILURE, kind)
        for kind in (ErrorKind.MISSING_CREDENTIALS, ErrorKind.CONFIGURATION, ErrorKind.TIMEOUT, ErrorKind.RATE_LIMIT)
    ],
])
def test_failure_preserves_game_state(game, provider, outcome, code):
    session = game[2]
    before = session.observation()
    result = step(game, provider)
    assert result.outcome == outcome and result.error.code == code
    assert "private diagnostic" not in result.model_dump_json()
    assert result.resulting_turn == before.turn
    assert result.execution is None
    assert session.observation() == before and session.history() == ()


def test_controller_revalidates_mutated_typed_decision(game):
    class BadProvider(FakeProvider):
        def generate_decision(self, context):
            proposal: AgentDecision = super().generate_decision(context)
            proposal.action.direction = "diagonal"
            return proposal

    before = game[2].observation()
    result = step(game, BadProvider('{"action":{"type":"move","direction":"east"},"explanation":"Go."}'))
    assert result.outcome == AgentTurnOutcome.INVALID_DECISION
    assert result.execution is None and game[2].observation() == before


def test_unknown_session_and_empty_objective_skip_inference(game):
    class UncalledProvider:
        def generate_decision(self, context):
            pytest.fail("Inference should not run.")

    provider = UncalledProvider()
    assert execute_agent_turn(game[0], "missing", "Explore", provider).outcome == AgentTurnOutcome.UNKNOWN_SESSION
    assert step(game, provider, objective=" ").outcome == AgentTurnOutcome.INVALID_OBJECTIVE
    assert game[2].observation().turn == 0


def test_original_agent_request_can_be_replayed_without_reexecuting(game):
    session = game[2]
    result = step(game, fake(move("east")))
    request = session.history()[0].request
    assert session.submit(request) == result.execution
    assert session.observation() == result.observation
    assert len(session.history()) == 1


def test_conflicting_submission_preserves_engine_rejection(game, monkeypatch):
    session = game[2]
    session.submit({"request_id": "duplicate", "expected_turn": 0, "action": move("east")})
    monkeypatch.setattr("backend.agent.controller.uuid4", lambda: "duplicate")
    result = step(game, fake(move("west")))
    assert result.outcome == AgentTurnOutcome.REJECTED
    assert result.execution.status == ActionStatus.REJECTED
    assert result.observed_turn == result.resulting_turn == 1
    assert len(session.history()) == 1


def test_simultaneous_proposals_for_same_turn_execute_only_once(game):
    ready = Barrier(2)

    class ConcurrentProvider(FakeProvider):
        def generate_decision(self, context):
            ready.wait(timeout=5)
            return super().generate_decision(context)

    provider = ConcurrentProvider('{"action":{"type":"move","direction":"east"},"explanation":"Explore."}')
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(step, game, provider) for _ in range(2)]
        results = [future.result(timeout=10) for future in futures]

    assert {result.outcome for result in results} == {AgentTurnOutcome.APPLIED, AgentTurnOutcome.STALE}
    assert all(result.observed_turn == 0 and result.resulting_turn == 1 for result in results)
    assert game[2].observation().position == (4, 6)
    assert len(game[2].history()) == 1


@pytest.mark.parametrize("interruption", ["manual", "restart", "restart_at_zero"])
def test_changes_during_inference_make_proposal_stale(game, interruption):
    session = game[2]
    if interruption == "restart":
        session.submit({"request_id": "setup", "expected_turn": 0, "action": move("east")})
    started, release = Event(), Event()

    class WaitingProvider(FakeProvider):
        def generate_decision(self, context):
            started.set()
            assert release.wait(timeout=5)
            return super().generate_decision(context)

    provider = WaitingProvider('{"action":{"type":"move","direction":"east"},"explanation":"Explore."}')
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(step, game, provider)
        try:
            assert started.wait(timeout=5)
            if interruption == "manual":
                applied = pool.submit(session.submit, {
                    "request_id": "manual", "expected_turn": 0, "action": move("west"),
                }).result(timeout=3)
                assert applied.status == ActionStatus.APPLIED
                expected = session.observation()
            else:
                expected = pool.submit(session.restart).result(timeout=3)
        finally:
            release.set()
        result = pending.result(timeout=5)

    assert result.outcome == AgentTurnOutcome.STALE and result.execution is None
    assert result.observed_turn == int(interruption == "restart")
    assert result.observation == expected == session.observation()
    assert len(session.history()) == int(interruption == "manual")


def test_independent_sessions(game):
    sessions, _, first = game
    second_id, second = sessions.create()
    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(step, game, fake(move("east")))
        two = pool.submit(step, (sessions, second_id, second), fake(move("west")))
        assert one.result(timeout=5).observation.position == (4, 6)
        assert two.result(timeout=5).observation.position == (2, 6)
    assert first.observation().turn == second.observation().turn == 1


def test_supervised_guard_route_reaches_victory_and_stops(game):
    directions = {"e": "east", "w": "west", "n": "north", "s": "south"}
    route = [
        *"eesswws", {"type": "pickup", "item_id": "decoy"}, *"neenneennnee",
        {"type": "use_item", "item_id": "decoy", "target": "vault_guard"},
        *"eeeesssee", {"type": "pickup", "item_id": "vault_treasure"}, *"wwnnnwwwwwwssswwwwww",
    ]
    for turn, action in enumerate(route, start=1):
        payload = move(directions[action]) if isinstance(action, str) else action
        result = step(game, fake(payload))
        assert result.outcome == AgentTurnOutcome.APPLIED
        assert result.resulting_turn == turn
    assert result.observation.status == GameStatus.VICTORY
    assert result.observation.position == (1, 6) and result.observation.health == 3
    assert result.observation.inventory == ("vault_treasure",)

    class UncalledProvider:
        def generate_decision(self, context):
            pytest.fail("Terminal session called the provider.")

    terminal = step(game, UncalledProvider())
    assert terminal.outcome == AgentTurnOutcome.TERMINAL
    assert terminal.observation == result.observation and terminal.execution is None


def test_supervised_armed_trap_defeat_stops_inference(game):
    directions = {"e": "east", "w": "west", "n": "north", "s": "south"}
    route = [
        *"eessww", {"type": "pickup", "item_id": "bronze_key"}, *"eenneessse",
        {"type": "use_item", "item_id": "bronze_key", "target": "bronze_door"}, *"eeewewe",
    ]
    for action in route:
        payload = move(directions[action]) if isinstance(action, str) else action
        result = step(game, fake(payload))
        assert result.execution.status == ActionStatus.APPLIED
    assert (result.observation.status, result.observation.health) == (GameStatus.DEFEAT, 0)

    class UncalledProvider:
        def generate_decision(self, context):
            pytest.fail("Defeated session called the provider.")

    terminal = step(game, UncalledProvider())
    assert terminal.outcome == AgentTurnOutcome.TERMINAL
    assert terminal.observation == result.observation and terminal.execution is None
