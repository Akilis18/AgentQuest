"""Deterministic, advisory short-term plans from public evidence."""

import os
import re
from collections import deque
from dataclasses import dataclass, replace
from enum import StrEnum

from backend.engine.models import (
    Action, ActionResult, ActionStatus, Coordinate, Definition, GameStatus,
    InspectAction, ItemKind, MoveAction, Tile,
)
from backend.engine.observations import Observation
from backend.engine.rules import OFFSETS, neighbors


ROUTE_LIMIT = 4
_BLOCKING = {"locked", "alert", "armed"}


class GoalKind(StrEnum):
    EXPLORE = "explore"
    INVESTIGATE = "investigate"
    INSPECT = "inspect"
    COLLECT = "collect"
    RESOLVE = "resolve"
    RETURN = "return"


class GoalStatus(StrEnum):
    ACTIVE = "active"
    COMPLETED = "completed"
    BLOCKED = "blocked"
    INVALIDATED = "invalidated"


class Subgoal(Definition):
    kind: GoalKind
    target: str | Coordinate | None = None
    description: str
    status: GoalStatus = GoalStatus.ACTIVE
    created_turn: int
    evidence_turn: int | None = None


class PlanSummary(Definition):
    active: Subgoal | None
    previous: Subgoal | None
    reason: str
    known_route: tuple[Coordinate, ...] = ()


GoalKey = tuple[GoalKind, str | Coordinate | None]


@dataclass(frozen=True)
class PlanState:
    objective: str = ""
    active: Subgoal | None = None
    previous: Subgoal | None = None
    reason: str = "Selected using public observations."
    treasure_ids: tuple[str, ...] = ()
    deferred: tuple[GoalKey, ...] = ()
    public_evidence: int | None = None


def planning_enabled() -> bool:
    return os.getenv("AGENT_PLANNING_ENABLED", "false").strip().lower() == "true"


def _key(goal: Subgoal) -> GoalKey:
    return goal.kind, goal.target


def _public_paths(observed: Observation) -> dict[Coordinate, tuple[Coordinate, ...]]:
    """Find paths over discovered tiles, avoiding last-known blockers."""
    blocked = {obj.position for obj in observed.objects if obj.status in _BLOCKING}
    walkable = {tile.position for tile in observed.tiles if tile.tile != Tile.WALL} - blocked
    paths: dict[Coordinate, tuple[Coordinate, ...]] = {observed.position: ()}
    pending = deque([observed.position])
    while pending:
        position = pending.popleft()
        for adjacent in sorted(neighbors(position)):
            if adjacent in walkable and adjacent not in paths:
                paths[adjacent] = (*paths[position], adjacent)
                pending.append(adjacent)
    return paths


def _words(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", value.lower()))


def _candidates(
    state: PlanState, observed: Observation, visited: set[Coordinate],
) -> list[tuple[int, Subgoal, tuple[Coordinate, ...]]]:
    paths = _public_paths(observed)
    objective = _words(state.objective)
    words = set(objective.split())
    treasure_mission = (
        "treasure" in words and bool(words & {"find", "collect", "retrieve", "recover", "return", "escape"})
        and not words & {"avoid", "leave", "ignore", "without", "not", "never", "no", "don", "t"}
    )
    exploring = treasure_mission or objective.startswith(("explore", "scout", "map "))
    options = []

    def add(priority: int, kind: GoalKind, target: str | Coordinate | None,
            description: str, destinations: tuple[Coordinate, ...]) -> None:
        possible = [paths[position] for position in destinations if position in paths]
        if possible and (kind, target) not in state.deferred:
            goal = Subgoal(kind=kind, target=target, description=description, created_turn=observed.turn)
            options.append((priority, goal, min(possible, key=lambda path: (len(path), path))))

    if treasure_mission and words & {"return", "escape", "exit"} and set(state.treasure_ids).intersection(observed.inventory):
        for tile in observed.tiles:
            if tile.tile == Tile.EXIT:
                add(0, GoalKind.RETURN, tile.position, "Return to the discovered exit with the treasure.", (tile.position,))

    for obj in sorted(observed.objects, key=lambda item: item.id):
        if len(obj.id.encode()) > 64:
            continue
        approach = (obj.position, *neighbors(obj.position))
        named_inspection = objective.startswith("inspect ") and objective[8:] in {
            _words(obj.id), "the " + _words(obj.id),
        }
        if named_inspection:
            add(1, GoalKind.INSPECT, obj.id, "Inspect the object named in the objective.", approach)
        if treasure_mission and obj.item_kind is not None and obj.id not in observed.inventory:
            priority = 1 if obj.item_kind == ItemKind.TREASURE else 2
            add(priority, GoalKind.COLLECT, obj.id, "Collect the discovered item.", (obj.position,))
        if treasure_mission and obj.status in _BLOCKING:
            add(3, GoalKind.RESOLVE, obj.id, "Investigate or resolve the observed obstacle.", approach)

    if exploring:
        discovered = {tile.position for tile in observed.tiles}
        for position in sorted(paths.keys() - visited - {observed.position}):
            if any(x >= 0 and y >= 0 and (x, y) not in discovered for x, y in neighbors(position)):
                add(4, GoalKind.EXPLORE, position, "Explore the edge of the discovered map.", (position,))

    add(5, GoalKind.INVESTIGATE, None, "Gather public information relevant to the objective.", (observed.position,))
    return sorted(options, key=lambda item: (item[0], len(item[2]), str(item[1].target)))


def _transition(state: PlanState, status: GoalStatus, turn: int, reason: str) -> PlanState:
    assert state.active is not None
    active = state.active.model_copy(update={"status": status, "evidence_turn": turn})
    return replace(state, active=None, previous=active, reason=reason)


def prepare(state: PlanState, objective: str, observed: Observation, visited: set[Coordinate]) -> tuple[PlanState, PlanSummary]:
    """Reassess from the same observation used for inference."""
    evidence = hash((
        tuple(sorted((tile.position, tile.tile) for tile in observed.tiles)),
        tuple(sorted((obj.id, obj.position, obj.status) for obj in observed.objects)),
        tuple(sorted(observed.inventory)),
    ))
    if state.public_evidence != evidence:
        state = replace(state, deferred=(), public_evidence=evidence)
    if state.objective != objective:
        if state.active is not None:
            state = _transition(state, GoalStatus.INVALIDATED, observed.turn, "The player changed the objective.")
        state = replace(state, objective=objective, deferred=())
    treasures = tuple(sorted(set(state.treasure_ids) | {
        obj.id for obj in observed.objects if obj.item_kind == ItemKind.TREASURE
    })[:16])
    state = replace(state, treasure_ids=treasures)
    if state.active is not None:
        state = _assess(state, observed)
    if observed.status != GameStatus.IN_PROGRESS:
        return state, PlanSummary(active=None, previous=state.previous, reason=state.reason)

    options = _candidates(state, observed, visited)
    best = options[0]
    matching = next((item for item in options if state.active and _key(item[1]) == _key(state.active)), None)
    if state.active and matching is None:
        state = _transition(state, GoalStatus.INVALIDATED, observed.turn, "Public evidence no longer supports this target or route.")
    elif matching and best[0] < matching[0]:
        state = _transition(state, GoalStatus.INVALIDATED, observed.turn, "Public evidence supports a higher-priority subgoal.")
    elif matching:
        best = matching
    state = replace(state, active=state.active or best[1])
    return state, PlanSummary(
        active=state.active, previous=state.previous, reason=state.reason,
        known_route=best[2][:ROUTE_LIMIT],
    )


def _assess(state: PlanState, observed: Observation) -> PlanState:
    goal = state.active
    if goal is None:
        return state
    if goal.kind == GoalKind.COLLECT and goal.target in observed.inventory:
        return _transition(state, GoalStatus.COMPLETED, observed.turn, "The item is in public inventory.")
    if goal.kind == GoalKind.RESOLVE:
        obj = next((obj for obj in observed.objects if obj.id == goal.target), None)
        if obj and obj.status in {"unlocked", "distracted", "disarmed"}:
            return _transition(state, GoalStatus.COMPLETED, observed.turn, "The observed obstacle changed state.")
    if goal.kind == GoalKind.EXPLORE and goal.target == observed.position:
        return _transition(state, GoalStatus.COMPLETED, observed.turn, "The adventurer reached the selected tile.")
    if goal.kind == GoalKind.RETURN and goal.target == observed.position and observed.status == GameStatus.VICTORY:
        return _transition(state, GoalStatus.COMPLETED, observed.turn, "The engine reported victory at the exit.")
    return state


def advance(
    state: PlanState, plan: PlanSummary, before: Observation, after: Observation,
    action: Action, result: ActionResult, *, block_streak: int, visited: set[Coordinate],
) -> tuple[PlanState, PlanSummary]:
    """Apply only the outcome confirmed by the session's guarded submission."""
    state = _assess(state, after)
    goal = state.active
    if goal is not None:
        target = getattr(action, "target", getattr(action, "item_id", None))
        obj = next((obj for obj in before.objects if obj.id == goal.target), None)
        targets_goal = goal.target is not None and (target == goal.target or (obj is not None and target == obj.position))
        follows_route = isinstance(action, MoveAction) and plan.known_route and tuple(
            value + delta for value, delta in zip(before.position, OFFSETS[action.direction], strict=True)
        ) == plan.known_route[0]
        if goal.kind == GoalKind.INSPECT and isinstance(action, InspectAction) and targets_goal and result.status == ActionStatus.APPLIED:
            state = _transition(state, GoalStatus.COMPLETED, after.turn, "The engine applied the inspection.")
            state = replace(state, deferred=(*state.deferred, _key(goal))[-4:])
        elif result.status == ActionStatus.BLOCKED and block_streak >= 2 and (targets_goal or follows_route):
            state = _transition(state, GoalStatus.BLOCKED, after.turn, "Repeated blocked attempts affected this subgoal.")
            state = replace(state, deferred=(*state.deferred, _key(goal))[-4:])
        elif after.status != GameStatus.IN_PROGRESS:
            state = _transition(state, GoalStatus.INVALIDATED, after.turn, "The game has ended.")
    return prepare(state, state.objective, after, visited)
