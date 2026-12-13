"""Scripted engine scenarios and a labeled public route-invalidation fixture."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from backend.agent.memory import RunMemory
from backend.agent.models import AgentContext
from backend.agent.planning import PlanState, prepare
from backend.engine.models import KnownObject
from backend.engine.observations import Observation, ObservedTile


OBJECTIVE = "Find the treasure and return safely."


def last_context(evaluation):
    return json.loads(evaluation.captures[-1]["messages"][1]["content"])


def initial(evaluation, game):
    result = game.walk("e", phase="measured_move")
    evaluation.check("One applied move to the adjacent tile", result.observation.position == (4, 6))
    context = last_context(evaluation)
    evaluation.check("Spawn exposes only the five local tiles and entrance plaque",
                     len(context["observation"]["visible_tiles"]) == 5
                     and not context["observation"]["remembered_tiles"]
                     and {item["id"] for item in context["observation"]["objects"]} == {"entrance_plaque"})
    evaluation.check("Initial visit has count one",
                     context["memory"]["visits"] == [{"position": [3, 6], "count": 1}]
                     if evaluation.flags["use_memory"] else None)
    evaluation.check("Initial public exploration or investigation subgoal",
                     context["plan"]["active"]["kind"] in {"explore", "investigate"}
                     if evaluation.flags["use_planning"] else None)


def blocks(evaluation, game):
    action = {"type": "move", "direction": "north"}
    game.step(action, expected="blocked")
    first_block = game.step(action, expected="blocked", replay=True)
    evaluation.check("Two consumed blocks and unchanged position",
                     first_block.resulting_turn == 2 and first_block.observation.position == (3, 6))
    if evaluation.flags["use_memory"]:
        evaluation.check("One block does not trigger the repeated-block hint", not any(
            "consecutive" in hint for hint in last_context(evaluation)["memory"]["recovery_hints"]
        ))
    game.step(None, phase="context_probe", expected="invalid_decision")
    memory = last_context(evaluation).get("memory")
    evaluation.check("Repeated blocks activate recovery at two attempts",
                     any("consecutive" in hint for hint in memory["recovery_hints"]) if memory else None)
    evaluation.check("One recorded obstacle at the publicly observed origin and direction", (
        memory["recent_obstacles"] == [{"origin": [3, 6], "direction": "north", "reported_blocker": "terrain"}]
    ) if memory else None)
    evaluation.check("Retry did not duplicate memory updates", (
        [entry["status"] for entry in memory["recent_actions"]] == ["blocked", "blocked"]
    ) if memory else None)
    evaluation.check("Diagnostic probe executed no replacement action", game.session.observation().turn == 2)


def movement_loop(evaluation, game):
    game.walk("ew")
    game.walk("e", phase="single_backtrack_control")
    before = last_context(evaluation).get("memory")
    evaluation.check("Single backtrack has no alternating-movement hint",
                     not any("alternated" in hint for hint in before["recovery_hints"]) if before else None)
    game.step(None, phase="loop_context_probe", expected="invalid_decision")
    after = last_context(evaluation).get("memory")
    evaluation.check("Four observed positions trigger loop hint",
                     any("alternated" in hint for hint in after["recovery_hints"]) if after else None)
    evaluation.check("Observed positions follow A–B–A–B",
                     [entry["after"]["position"] for entry in evaluation.steps[:3]] == [[4, 6], [3, 6], [4, 6]])


def discovery(evaluation, game):
    guard = game.walk("eeeennnee")
    evaluation.check("Guard appears in the public observation",
                     any(obj.kind == "guard" and obj.status == "alert" for obj in guard.observation.objects))
    item = game.walk("wwssswwss")
    items = {obj.id for obj in item.observation.objects if obj.kind == "item"}
    evaluation.check("Public item discovery is new", bool(items) and not any(
        obj.id in items for obj in guard.observation.objects
    ))
    evaluation.check("Planner revises toward a newly discovered item", (
        guard.plan.active.kind == "resolve" and item.plan.active.kind == "collect" and item.plan.active.target in items
    ) if evaluation.flags["use_planning"] else None)
    game.step(None, phase="discovery_context_probe", expected="invalid_decision")
    context = last_context(evaluation)
    evaluation.check("Provider receives the observed items", items <= {obj["id"] for obj in context["observation"]["objects"]})
    evaluation.check("Memory carries the observed discovery count",
                     context["memory"]["remembered_object_count"] == len(item.observation.objects)
                     if evaluation.flags["use_memory"] else None)


def resolution(evaluation, game):
    game.walk("eessw")
    game.step({"type": "pickup", "item_id": "toolkit"})
    game.walk("w")
    game.step({"type": "pickup", "item_id": "bronze_key"})
    game.walk("s")
    game.step({"type": "pickup", "item_id": "decoy"})
    before = game.walk("neenneennnee")
    evaluation.check("Public observation shows held Decoy and alert guard",
                     "decoy" in before.observation.inventory and any(obj.status == "alert" for obj in before.observation.objects))
    result = game.step({"type": "use_item", "item_id": "decoy", "target": "vault_guard"}, phase="measured_resolution")
    evaluation.check("One applied action distracts guard and consumes Decoy", (
        result.resulting_turn == before.resulting_turn + 1 and "decoy" not in result.observation.inventory
        and any(obj.status == "distracted" for obj in result.observation.objects)
    ))
    evaluation.check("Planner completes the matching obstacle goal from the public change", (
        result.plan.previous.status == "completed" and result.plan.previous.target == "vault_guard"
    ) if evaluation.flags["use_planning"] else None)
    game.step(None, phase="resolution_context_probe", expected="invalid_decision")
    memory = last_context(evaluation).get("memory")
    evaluation.check("Memory contains the authoritative applied use-item action", (
        memory["recent_actions"][-1] == {
            "action": {"type": "use_item", "item_id": "decoy", "target": "vault_guard"}, "status": "applied",
        }
    ) if memory else None)


def return_to_exit(evaluation, game):
    game.walk("we")  # Discover the exit before following the scripted Guard Post route.
    game.walk("eesswws")
    game.step({"type": "pickup", "item_id": "decoy"})
    game.walk("neenneennnee")
    game.step({"type": "use_item", "item_id": "decoy", "target": "vault_guard"})
    game.walk("eeeesssee")
    treasure = game.step({"type": "pickup", "item_id": "vault_treasure"}, phase="measured_treasure_pickup")
    evaluation.check("Exit and treasure are publicly established",
                     "vault_treasure" in treasure.observation.inventory and any(t.tile == "E" for t in treasure.observation.tiles))
    evaluation.check("Planner selects known exit after acquiring treasure",
                     treasure.plan.active.kind == "return" if evaluation.flags["use_planning"] else None)
    result = game.walk("wwnnnwwwwwwssswwwwww", phase="scripted_return")
    evaluation.check("Scripted return reaches victory with full health",
                     result.observation.status == "victory" and result.observation.health == 3)
    evaluation.check("Return subgoal completes at victory", (
        result.plan.active is None and result.plan.previous.kind == "return"
        and result.plan.previous.status == "completed"
    ) if evaluation.flags["use_planning"] else None)


def revision(evaluation, game):
    game.step({"type": "move", "direction": "east"}, objective="Inspect entrance plaque.")
    changed = "Leave all items alone."
    game.step({"type": "move", "direction": "west"}, objective=changed, phase="objective_change")
    context = last_context(evaluation)
    evaluation.check("Changed objective reaches the provider unchanged", context["objective"] == changed)
    evaluation.check("Objective change invalidates the prior plan", (
        context["plan"]["previous"]["status"] == "invalidated"
        and context["plan"]["active"].get("target") is None
    ) if evaluation.flags["use_planning"] else None)

    # Test only the planner's public-evidence boundary. Forgotten Vault has
    # no closing-door mechanic, so the newly visible blocker is a fixture.
    fixture = Observation(
        position=(3, 6), health=3, inventory=(), status="in_progress", turn=2,
        tiles=tuple(ObservedTile(position=(x, 6), tile=".", visible=x != 5) for x in (3, 4, 5)),
        objects=(KnownObject(id="fixture_treasure", position=(5, 6), kind="item", item_kind="treasure"),),
    )
    blocked = fixture.model_copy(update={"objects": (*fixture.objects,
        KnownObject(id="fixture_door", position=(4, 6), kind="door", status="locked"))})
    state = PlanState()
    memory = RunMemory(fixture) if evaluation.flags["use_memory"] else None
    plans = []
    for observation, label in [(fixture, "synthetic_route_before"), (blocked, "synthetic_route_after")]:
        plan = None
        if evaluation.flags["use_planning"]:
            state, plan = prepare(state, OBJECTIVE, observation, {fixture.position})
        plans.append(plan)
        game.inspect_fixture(label,
            AgentContext(objective=OBJECTIVE, observation=observation,
                         memory=memory.summary(observation) if memory else None, plan=plan)
        )
    before, after = plans
    evaluation.check("Newly observed blocker invalidates the old route", (
        before.known_route == ((4, 6), (5, 6)) and after.previous.status == "invalidated"
        and (4, 6) not in after.known_route
    ) if evaluation.flags["use_planning"] else None)
    evaluation.check("The synthetic route fixture executes no game actions", game.session.observation().turn == 2)


def restart(evaluation, game):
    started, release = Event(), Event()
    _, independent = game.sessions.create()
    original = independent.observation()

    def pause():
        started.set()
        if not release.wait(timeout=5):
            raise RuntimeError("Fixture did not release the pending proposal.")

    with ThreadPoolExecutor(max_workers=1) as worker:
        result = worker.submit(
            game.step, {"type": "move", "direction": "east"},
            phase="in_flight_restart", expected="stale", interrupt=pause,
        )
        try:
            if not started.wait(timeout=5):
                raise RuntimeError("Fixture did not start the pending proposal.")
            game.session.restart()
        finally:
            release.set()
        result.result(timeout=5)
    game.step(None, phase="fresh_run_context_probe", expected="invalid_decision")
    latest = last_context(evaluation)
    evaluation.check("Stale proposal consumes zero turns and other session is unchanged",
                     game.session.observation().turn == 0 and independent.observation() == original)
    evaluation.check("Restart clears memory",
                     latest["memory"]["recent_actions"] == [] if evaluation.flags["use_memory"] else None)
    evaluation.check("Restart creates fresh planning context",
                     "previous" not in latest["plan"] if evaluation.flags["use_planning"] else None)


SCENARIOS = {
    "S01": ("Initial exploration", initial),
    "S02": ("Repeated blocked movement", blocks),
    "S03": ("Movement loop with backtrack control", movement_loop),
    "S04": ("Public item and obstacle discovery", discovery),
    "S05": ("Authoritative obstacle resolution", resolution),
    "S06": ("Return to known exit", return_to_exit),
    "S07": ("Objective and public-route revision", revision),
    "S08": ("Restart during inference", restart),
}
