import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from backend.agent.controller import execute_agent_turn
from backend.agent.observations import prompt_context
from backend.agent.planning import GoalKind, GoalStatus, PlanState, prepare
from backend.agent.prompts import system_prompt, user_message
from backend.agent.provider import DecisionError, ErrorKind
from backend.agent.providers.fake_provider import FakeProvider
from backend.engine.models import KnownObject
from backend.engine.observations import Observation, ObservedTile
from backend.engine.session import GameSessions
from backend.engine.world import load_world


TREASURE_MISSION = "Find the treasure and return safely."


def tiles(*positions):
    return tuple(ObservedTile(position=position, tile=".", visible=True) for position in positions)


def observed(*, position=(3, 6), known_tiles=(), objects=(), inventory=(), turn=0):
    return Observation(
        position=position, health=3, turn=turn, status="in_progress",
        inventory=inventory, tiles=known_tiles, objects=objects,
    )


class Provider(FakeProvider):
    def __init__(self, action=None):
        super().__init__(json.dumps({
            "action": action or {"type": "move", "direction": "east"},
            "explanation": "Test decision.",
        }))
        self.contexts = []

    def generate_decision(self, context):
        self.contexts.append(context)
        return super().generate_decision(context)


@pytest.fixture
def game(monkeypatch):
    monkeypatch.setenv("AGENT_MEMORY_ENABLED", "true")
    monkeypatch.setenv("AGENT_PLANNING_ENABLED", "true")
    registry = GameSessions(load_world())
    return registry, *registry.create()


def step(game, provider=None, objective=TREASURE_MISSION, **kwargs):
    return execute_agent_turn(game[0], game[1], objective, provider or Provider(), **kwargs)


def test_initial_selection_is_stable_and_persists():
    public = observed(known_tiles=tiles((3, 6), (2, 6), (4, 6)))
    state, plan = prepare(PlanState(), "Explore safely.", public, {(3, 6)})
    assert plan.active.kind == GoalKind.EXPLORE
    assert plan.active.target == (2, 6)
    assert plan.known_route == ((2, 6),)
    later = public.model_copy(update={"turn": 1, "tiles": tuple(reversed(public.tiles))})
    _, next_plan = prepare(state, "Explore safely.", later, {(3, 6)})
    assert next_plan.active == plan.active


def test_generic_objective_does_not_invent_a_target():
    public = observed(known_tiles=tiles((3, 6), (2, 6), (4, 6)))
    state, plan = prepare(PlanState(), "Avoid collecting the treasure.", public, {(3, 6)})
    assert state.objective == "Avoid collecting the treasure."
    assert plan.active.kind == GoalKind.INVESTIGATE
    assert plan.active.target is None and plan.known_route == ()


@pytest.mark.parametrize("constraint", ["unknown", "locked", "armed"])
def test_routes_never_cross_unknown_tiles_or_known_blockers(constraint):
    known = tiles((3, 6), (5, 6))
    objects = [KnownObject(id="test_treasure", position=(5, 6), kind="item", item_kind="treasure")]
    if constraint != "unknown":
        known += tiles((4, 6))
        kind = "door" if constraint == "locked" else "trap"
        objects.append(KnownObject(id="barrier", position=(4, 6), kind=kind, status=constraint))
    _, plan = prepare(PlanState(), TREASURE_MISSION, observed(known_tiles=known, objects=objects), {(3, 6)})
    assert plan.active.target != "test_treasure"
    assert plan.known_route == ()


def test_return_goal_uses_only_discovered_exit_and_limits_route_length():
    known = tiles(*((x, 6) for x in range(1, 10))) + (
        ObservedTile(position=(0, 6), tile="E", visible=False),
    )
    treasure = KnownObject(id="known_treasure", position=(9, 6), kind="item", item_kind="treasure")
    before = observed(position=(9, 6), known_tiles=known, objects=(treasure,))
    state, plan = prepare(PlanState(), TREASURE_MISSION, before, {(9, 6)})
    assert plan.active.kind == GoalKind.COLLECT
    after = observed(position=(9, 6), known_tiles=known, turn=1, inventory=(treasure.id,))
    _, plan = prepare(state, TREASURE_MISSION, after, {(9, 6)})
    assert plan.active.kind == GoalKind.RETURN and plan.active.target == (0, 6)
    assert plan.previous.status == GoalStatus.COMPLETED
    assert plan.known_route == ((8, 6), (7, 6), (6, 6), (5, 6))
    unknown_exit = after.model_copy(update={"tiles": known[:-1]})
    _, plan = prepare(state, TREASURE_MISSION, unknown_exit, {(9, 6)})
    assert plan.active.kind != GoalKind.RETURN


def walk(game, sequence):
    directions = dict(n="north", s="south", e="east", w="west")
    for letter in sequence:
        result = step(game, Provider({"type": "move", "direction": directions[letter]}))
        assert result.outcome == "applied"
    return result


def test_real_exploration_discovers_guard_then_revises_on_item_discovery(game):
    result = walk(game, "eeeennnee")
    assert result.plan.active.kind == GoalKind.RESOLVE
    assert result.plan.active.target == "vault_guard"
    result = walk(game, "wwssswwss")
    assert result.plan.active.kind == GoalKind.COLLECT
    assert result.plan.previous.status == GoalStatus.INVALIDATED
    assert result.plan.active.target in {obj.id for obj in result.observation.objects}


def test_resolve_subgoal_completes_when_engine_confirms_guard_distraction(game):
    walk(game, "eessw")
    step(game, Provider({"type": "pickup", "item_id": "toolkit"}))
    walk(game, "w")
    step(game, Provider({"type": "pickup", "item_id": "bronze_key"}))
    walk(game, "s")
    step(game, Provider({"type": "pickup", "item_id": "decoy"}))
    result = walk(game, "neenneennnee")
    assert (result.plan.active.kind, result.plan.active.target) == (GoalKind.RESOLVE, "vault_guard")
    result = step(game, Provider({"type": "use_item", "item_id": "decoy", "target": "vault_guard"}))
    assert result.execution.status == "applied"
    assert result.plan.previous.status == GoalStatus.COMPLETED
    assert result.plan.previous.target == "vault_guard"


def test_real_inspection_completes_and_objective_change_invalidates(game):
    provider = Provider({"type": "inspect", "target": "entrance_plaque"})
    result = step(game, provider, objective="Inspect the entrance plaque.")
    assert provider.contexts[0].plan.active.kind == GoalKind.INSPECT
    assert result.outcome == "applied"
    assert result.plan.previous.status == GoalStatus.COMPLETED
    assert result.plan.previous.target == "entrance_plaque"

    changed = Provider()
    step(game, changed, objective="Leave all items alone.")
    context = changed.contexts[0]
    assert context.objective == "Leave all items alone."
    assert context.plan.active.kind == GoalKind.INVESTIGATE
    assert context.plan.previous.status == GoalStatus.INVALIDATED
    assert "changed the objective" in context.plan.reason


def test_repeated_block_on_active_item_goal_replans_without_replacing_actions(game):
    result = walk(game, "eess")
    assert result.plan.active.kind == GoalKind.COLLECT
    item = result.plan.active.target
    provider = Provider({"type": "pickup", "item_id": item})
    first = step(game, provider)
    assert first.outcome == "blocked" and first.plan.active.target == item
    second = step(game, provider)
    assert second.outcome == "blocked"
    assert second.execution.turn == first.execution.turn + 1
    assert second.plan.previous.status == GoalStatus.BLOCKED
    assert second.plan.previous.target == item
    assert second.plan.active.target != item
    assert len(provider.contexts) == 2


def test_real_controller_reaches_public_return_goal(game):
    walk(game, "eesswws")
    step(game, Provider({"type": "pickup", "item_id": "decoy"}))
    walk(game, "neenneennnee")
    distracted = step(game, Provider({"type": "use_item", "item_id": "decoy", "target": "vault_guard"}))
    assert distracted.outcome == "applied"
    walk(game, "eeeesssee")
    result = step(game, Provider({"type": "pickup", "item_id": "vault_treasure"}))
    assert result.outcome == "applied"
    # The initial route did not discover the exit. It cannot be suggested yet.
    assert result.plan.active.kind != GoalKind.RETURN
    result = walk(game, "wwnnnwwwwwwssswwwww")
    assert result.observation.position == (2, 6)
    assert result.plan.active.kind == GoalKind.RETURN
    assert result.plan.active.target == (1, 6)
    result = walk(game, "w")
    assert result.observation.status == "victory"
    assert result.plan.active is None
    assert result.plan.previous.status == GoalStatus.COMPLETED


@pytest.mark.parametrize("failing", [FakeProvider("invalid JSON"), FakeProvider(
    error=DecisionError(ErrorKind.TIMEOUT, "Synthetic timeout"),
)])
def test_failed_proposal_cannot_complete_or_replace_persisted_plan(game, failing):
    before = step(game, Provider(), objective="Inspect the entrance plaque.")
    result = step(game, failing, objective="Different mission.")
    assert result.outcome in {"invalid_decision", "provider_failure"}
    provider = Provider()
    step(game, provider, objective="Inspect the entrance plaque.")
    assert provider.contexts[0].plan.active == before.plan.active


def test_concurrent_proposals_commit_only_winners_objective(game):
    ready = Barrier(2)

    class ConcurrentProvider(Provider):
        def generate_decision(self, context):
            ready.wait(5)
            return super().generate_decision(context)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(step, game, ConcurrentProvider(), "Inspect entrance plaque.")
        second = pool.submit(step, game, ConcurrentProvider(), "Explore safely.")
        results = [first.result(timeout=10), second.result(timeout=10)]
    assert {result.outcome for result in results} == {"applied", "stale"}
    assert game[2].observation().turn == 1
    winner = next(result for result in results if result.outcome == "applied")
    objective = "Inspect entrance plaque." if results[0] == winner else "Explore safely."
    next_provider = Provider()
    step(game, next_provider, objective=objective)
    assert next_provider.contexts[0].plan == winner.plan


def test_restart_at_same_turn_and_session_isolation(game):
    started, release = Event(), Event()

    class WaitingProvider(Provider):
        def generate_decision(self, context):
            started.set()
            assert release.wait(5)
            return super().generate_decision(context)

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(step, game, WaitingProvider(), "Inspect entrance plaque.")
        try:
            assert started.wait(5)
            game[2].restart()
            second_provider = Provider()
            step((game[0], *game[0].create()), second_provider)
        finally:
            release.set()
        assert pending.result(timeout=5).outcome == "stale"
    fresh = Provider()
    step(game, fresh)
    assert fresh.contexts[0].plan == second_provider.contexts[0].plan
    assert fresh.contexts[0].plan.previous is None
    assert fresh.contexts[0].memory.recent_actions == ()


def test_prompt_is_bounded_and_uses_no_synchronization_fields(game):
    provider = Provider()
    step(game, provider)
    context = provider.contexts[0]
    planning = prompt_context(context)["plan"]
    assert len(json.dumps(planning)) < 900
    assert all(field not in user_message(context) for field in (
        game[1], "vault_treasure", "created_turn", "evidence_turn", "request_id", "expected_turn",
    ))
    assert "advisory context" in system_prompt(context)


def test_default_planning_disabled_preserves_memory_only_context(game, monkeypatch):
    monkeypatch.delenv("AGENT_PLANNING_ENABLED")
    provider = Provider()
    result = step(game, provider)
    assert result.plan is None and provider.contexts[0].memory is not None
    assert "plan" not in prompt_context(provider.contexts[0])
    assert "advisory context" not in system_prompt(provider.contexts[0])


def test_planning_without_memory_is_configuration_error(game, monkeypatch):
    monkeypatch.setenv("AGENT_MEMORY_ENABLED", "false")
    provider = Provider()
    result = step(game, provider)
    assert result.outcome == "provider_failure" and result.error.code == "configuration"
    assert "AGENT_MEMORY_ENABLED=true" in result.error.message
    assert provider.contexts == []
    assert game[2].observation().turn == 0
