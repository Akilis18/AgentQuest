import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from backend.agent.controller import execute_agent_turn
from backend.agent.memory import HISTORY_LIMIT, OBJECT_LIMIT, TILE_LIMIT, VISIT_LIMIT, RunMemory
from backend.agent.models import AgentContext
from backend.agent.observations import prompt_context
from backend.agent.prompts import SYSTEM_PROMPT, system_prompt, user_message
from backend.agent.provider import DecisionError, ErrorKind
from backend.agent.providers.fake_provider import FakeProvider
from backend.engine.models import ActionResult, KnownObject, MoveAction
from backend.engine.observations import ObservedTile
from backend.engine.session import GameSessions
from backend.engine.world import load_world


class RecordingProvider(FakeProvider):
    def __init__(self, direction="east"):
        super().__init__(json.dumps({
            "action": {"type": "move", "direction": direction}, "explanation": "Explore.",
        }))
        self.contexts = []

    def generate_decision(self, context):
        self.contexts.append(context)
        return super().generate_decision(context)


@pytest.fixture
def game(monkeypatch):
    monkeypatch.setenv("AGENT_MEMORY_ENABLED", "true")
    registry = GameSessions(load_world())
    session_id, session = registry.create()
    return registry, session_id, session


def step(game, provider, **kwargs):
    registry, session_id, _ = game
    return execute_agent_turn(registry, session_id, "Explore safely.", provider, **kwargs)


def test_public_memory_initializes_and_retains_discovery_and_visits(game):
    east = RecordingProvider()
    for _ in range(3):
        assert step(game, east).outcome == "applied"
    initial, second, third = east.contexts
    assert [(visit.position, visit.count) for visit in initial.memory.visits] == [((3, 6), 1)]
    assert initial.memory.recent_actions == ()
    assert second.memory.recent_actions[0].status == "applied"
    assert third.memory.remembered_tile_count > initial.memory.remembered_tile_count
    assert third.memory.remembered_object_count == 1
    west = RecordingProvider("west")
    for _ in range(3):
        step(game, west)
    step(game, east)
    visits = {visit.position: visit.count for visit in east.contexts[-1].memory.visits}
    assert visits[(3, 6)] == 2
    assert visits[(4, 6)] == 2
    payload = json.dumps(prompt_context(east.contexts[-1]))
    for forbidden in ("vault_treasure", "ground_items", "expected_turn", "request_id", game[1]):
        assert forbidden not in payload
    assert "supplied memory" in system_prompt(initial)


def test_repeated_blocks_report_facts_without_recording_movement(game):
    north = RecordingProvider("north")
    assert step(game, north).outcome == "blocked"
    assert step(game, north).outcome == "blocked"
    assert step(game, north).outcome == "blocked"
    memory = north.contexts[-1].memory
    assert [(visit.position, visit.count) for visit in memory.visits] == [((3, 6), 1)]
    assert [attempt.status for attempt in memory.recent_actions] == ["blocked", "blocked"]
    assert len(memory.recent_obstacles) == 1
    assert memory.recent_obstacles[0].reported_blocker == "terrain"
    assert "previous move north was blocked" in memory.recovery_hints[0]
    assert "consecutive attempts" in memory.recovery_hints[1]


def test_single_backtrack_is_not_a_loop(game):
    east, west = RecordingProvider(), RecordingProvider("west")
    step(game, east)
    step(game, west)
    step(game, east)
    assert east.contexts[-1].memory.recovery_hints == ()
    step(game, west)
    assert "alternated between two locations" in west.contexts[-1].memory.recovery_hints[0]


def test_manual_turn_breaks_recovery_streak(game):
    north = RecordingProvider("north")
    step(game, north)
    step(game, north)
    session = game[2]
    session.submit({
        "request_id": "manual", "expected_turn": 2,
        "action": {"type": "inspect", "target": [3, 6]},
    })
    step(game, north)
    assert north.contexts[-1].memory.recovery_hints == ()
    step(game, north)
    assert len(north.contexts[-1].memory.recovery_hints) == 1


@pytest.mark.parametrize("provider", [FakeProvider("malformed"), FakeProvider(
    error=DecisionError(ErrorKind.TIMEOUT, "Synthetic timeout"),
)])
def test_failed_inference_does_not_advance_memory(game, provider):
    east = RecordingProvider()
    step(game, east)
    previous = game[2].observation()
    result = step(game, provider)
    assert result.outcome in {"invalid_decision", "provider_failure"}
    assert game[2].observation() == previous
    step(game, east)
    assert len(east.contexts[-1].memory.recent_actions) == 1


def test_restart_and_independent_sessions_get_fresh_memory(game):
    registry, _, session = game
    east = RecordingProvider()
    step(game, east)
    second = registry.create()
    step((registry, *second), east)
    assert east.contexts[-1].memory.recent_actions == ()
    assert east.contexts[-1].memory.visits == east.contexts[0].memory.visits
    session.restart()
    step(game, east)
    assert east.contexts[-1].memory == east.contexts[0].memory


def test_concurrent_same_turn_records_only_authoritative_winner(game):
    ready = Barrier(2)

    class ConcurrentProvider(RecordingProvider):
        def generate_decision(self, context):
            ready.wait(5)
            return super().generate_decision(context)

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(step, game, ConcurrentProvider()) for _ in range(2)]
        outcomes = {future.result(timeout=10).outcome for future in pending}
    assert outcomes == {"applied", "stale"}
    east = RecordingProvider()
    step(game, east)
    assert len(east.contexts[0].memory.recent_actions) == 1
    assert game[2].observation().turn == 2


def test_restart_during_inference_never_updates_new_run_memory(game):
    started, release = Event(), Event()

    class WaitingProvider(RecordingProvider):
        def generate_decision(self, context):
            started.set()
            assert release.wait(5)
            return super().generate_decision(context)

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(step, game, WaitingProvider("north"))
        try:
            assert started.wait(5)
            game[2].restart()
        finally:
            release.set()
        assert pending.result(timeout=5).outcome == "stale"
    east = RecordingProvider()
    step(game, east)
    assert east.contexts[0].memory.recent_actions == ()
    assert east.contexts[0].memory.recent_obstacles == ()


def test_memory_limits_and_idempotent_recording(game):
    observation = game[2].observation()
    initial = observation.model_copy(update={
        "position": (0, 0),
        "tiles": tuple(ObservedTile(position=(i, 0), tile=".", visible=True) for i in range(TILE_LIMIT + 10)),
        "objects": tuple(KnownObject(id=f"item{i}", position=(i, 0), kind="item") for i in range(OBJECT_LIMIT + 10)),
    })
    memory = RunMemory(initial)
    action = MoveAction(type="move", direction="east")
    before = initial
    for turn in range(1, VISIT_LIMIT + 5):
        after = initial.model_copy(update={"turn": turn, "position": (turn, 0)})
        result = ActionResult(request_id="fixture", status="applied", turn=turn)
        memory.record(before, after, action, result)
        memory.record(before, after, action, result)
        before = after
    summary = memory.summary(before)
    assert (len(memory.visits), len(memory.recent)) == (VISIT_LIMIT, HISTORY_LIMIT)
    assert (summary.remembered_tile_count, summary.remembered_object_count) == (TILE_LIMIT, OBJECT_LIMIT)
    assert len(summary.visits) == 8 and len(summary.recent_actions) == 4
    assert all(visit.count == 1 for visit in summary.visits)


def test_default_disabled_preserves_existing_prompt(game, monkeypatch):
    monkeypatch.delenv("AGENT_MEMORY_ENABLED")
    east = RecordingProvider()
    before = game[2].observation()
    step(game, east)
    context = east.contexts[0]
    assert context.memory is None
    assert system_prompt(context) == SYSTEM_PROMPT
    assert user_message(context) == user_message(AgentContext(objective="Explore safely.", observation=before))
    assert set(json.loads(user_message(context))) == {"objective", "observation"}
